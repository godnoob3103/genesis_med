"use client";

import { useCallback, useEffect, useState } from "react";
import { z } from "zod";
import type { Run, RunId } from "../lib/contracts";
import { runId } from "../lib/contracts";
import { ResearchForm } from "./research-form";
import { ReplayCatalogue } from "./replay-catalogue";
import { RunMonitor } from "./run-monitor";
import { LiveWorkbench } from "./live-workbench";
import type { LLMStatus } from "../lib/live-contracts";

type View =
  | { readonly kind: "live-lab" }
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
  const [view, setView] = useState<View>({ kind: "live-lab" });
  const [liveStatus, setLiveStatus] = useState<LLMStatus | null>(null);
  const [legacyBackend, setLegacyBackend] = useState(false);
  const handleLiveUnavailable = useCallback(() => {
    setLegacyBackend(true);
    setView((prev) => (prev.kind === "live-lab" ? { kind: "research" } : prev));
  }, []);
  const showLegacyTabs = legacyBackend || view.kind !== "live-lab";
  const [busy, setBusy] = useState(false);
  const [theme, setTheme] = useState<z.infer<typeof themeSchema>>("system");
  const [linkError, setLinkError] = useState<string | null>(null);
  useEffect(() => {
    function readLocation(): void {
      const url = new URL(window.location.href);
      const id = url.searchParams.get("run");
      if (id === null) {
        const modeParam = url.searchParams.get("mode");
        if (modeParam === "REPLAY") setView({ kind: "replay" });
        else if (modeParam === "SCRIPTED") setView({ kind: "research" });
        else setView({ kind: "live-lab" });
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
      case "live-lab":
        break;
      case "research":
        url.searchParams.set("mode", "SCRIPTED");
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
        <span className="small">Live AI &amp; genomics research workbench</span>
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
          Research prototype only — not medical advice, diagnosis, or prescription software. Do not
          upload patient EHR or PII.
        </p>
      </div>
      <div className="workbench">
        <aside className="context" aria-label="Research context">
          {showLegacyTabs && (
            <nav className="mode-nav" aria-label="Research mode">
              <button
                aria-pressed={view.kind === "live-lab"}
                disabled={busy}
                onClick={() => choose({ kind: "live-lab" })}
              >
                REAL LAB
              </button>
              <button
                aria-pressed={
                  view.kind === "research" || (view.kind === "run" && view.mode !== "REPLAY")
                }
                disabled={busy}
                onClick={() => choose({ kind: "research" })}
              >
                SCRIPTED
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
          )}
          <dl className="source">
            <div>
              <dt>Current view</dt>
              <dd>
                {view.kind === "live-lab"
                  ? "REAL LAB (Live AI + Upload)"
                  : view.kind === "run"
                    ? view.mode
                    : view.kind === "replay"
                      ? "REPLAY catalogue"
                      : "SCRIPTED benchmark form"}
              </dd>
            </div>
            <div>
              <dt>Source</dt>
              <dd className="wrap">{source}</dd>
            </div>
            <div>
              <dt>Provider</dt>
              <dd>
                {view.kind === "live-lab"
                  ? liveStatus?.configured
                    ? `LIVE (${liveStatus.model})`
                    : "Not configured (no scripted fallback)"
                  : view.kind === "run"
                    ? (view.initial?.provider_mode ?? "See recorded provider in Workflow")
                    : "Scripted benchmark mode"}
              </dd>
            </div>
          </dl>
          <p className="small muted">
            {showLegacyTabs
              ? "REAL LAB calls your real LLM endpoint & NCBI PubMed directly with uploaded gene files. SCRIPTED/REPLAY are kept separate for deterministic benchmark tests."
              : "Calls your real LLM endpoint & NCBI PubMed directly with uploaded CSV/TSV gene files, plus empirical Bayes DE, bootstrap, GSEA, and optional holdout replication."}
          </p>
        </aside>
        <main id="main" tabIndex={-1}>
          {linkError !== null && (
            <div className="notice" role="alert">
              {linkError}
            </div>
          )}
          <div hidden={view.kind !== "live-lab"}>
            <LiveWorkbench
              onStatusChange={setLiveStatus}
              onLiveUnavailable={handleLiveUnavailable}
            />
          </div>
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
        {view.kind === "live-lab"
          ? "GENESIS MED · Live AI & genomics research workbench (research only, not medical advice)"
          : "GENESIS MED · Synthetic evidence for research evaluation"}
      </footer>
    </>
  );
}
