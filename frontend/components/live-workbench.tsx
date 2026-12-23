"use client";

import { useCallback, useEffect, useState } from "react";
import { z } from "zod";
import { MarkdownReport } from "./markdown-report";
import {
  datasetAuditSchema,
  datasetSummarySchema,
  liveRunSummarySchema,
  liveRunViewSchema,
  llmStatusSchema,
  llmTestSchema,
} from "../lib/live-contracts";
import type {
  DatasetAudit,
  DatasetSummary,
  GenePlotPoint,
  LiveRunSummary,
  LiveRunView,
  LLMStatus,
  LLMTestResult,
} from "../lib/live-contracts";

const datasetListSchema = z.array(datasetSummarySchema);
const runListSchema = z.array(liveRunSummarySchema);

async function parseErrorMessage(response: Response): Promise<string> {
  try {
    const raw: unknown = await response.json();
    if (typeof raw === "object" && raw !== null && "detail" in raw) {
      const detail = raw.detail;
      if (typeof detail === "object" && detail !== null) {
        const msg = "message" in detail && typeof detail.message === "string" ? detail.message : "";
        const code = "code" in detail && typeof detail.code === "string" ? detail.code : "";
        if (code && msg) return `${code}: ${msg}`;
        if (msg) return msg;
        if (code) return code;
      }
      if (typeof detail === "string") return detail;
    }
  } catch {
    // ignore malformed error body
  }
  return `HTTP ${response.status}`;
}

function formatSci(value: number): string {
  if (!Number.isFinite(value)) return "—";
  if (value === 0) return "0";
  if (Math.abs(value) < 0.001) return value.toExponential(2);
  return value.toFixed(4);
}

function LiveVolcano({ points }: { readonly points: readonly GenePlotPoint[] }) {
  const [selectedGene, setSelectedGene] = useState<string>("");
  if (points.length === 0) return null;
  const width = 760;
  const height = 340;
  const pad = { top: 20, right: 24, bottom: 44, left: 56 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  const xs = points.map((p) => p.log2fc);
  const ys = points.map((p) => -Math.log10(Math.max(p.p_value, 1e-300)));
  const maxAbsX = Math.max(1.5, ...xs.map((x) => Math.abs(x)));
  const maxY = Math.max(2, ...ys);

  const scaleX = (x: number) => pad.left + ((x + maxAbsX) / (2 * maxAbsX)) * plotW;
  const scaleY = (y: number) => pad.top + plotH - (y / maxY) * plotH;

  const active =
    points.find((p) => p.gene_id === selectedGene) ??
    points.find((p) => p.significant) ??
    points[0];

  return (
    <div className="live-card">
      <div className="live-card-head">
        <h3>Discovery Volcano Plot ({points.length} plotted genes)</h3>
        <label className="inline-label">
          Inspect gene
          <select
            value={active?.gene_id ?? ""}
            onChange={(event) => setSelectedGene(event.target.value)}
          >
            {points.slice(0, 200).map((p) => (
              <option key={p.gene_id} value={p.gene_id}>
                {p.gene_id}
              </option>
            ))}
          </select>
        </label>
      </div>
      <figure aria-label="Discovery volcano plot" style={{ margin: 0 }}>
        <svg
          className="live-volcano"
          viewBox={`0 0 ${width} ${height}`}
          aria-label="Discovery volcano plot"
        >
          <rect x={pad.left} y={pad.top} width={plotW} height={plotH} className="plot-frame" />
          <line
            x1={scaleX(-0.5)}
            x2={scaleX(-0.5)}
            y1={pad.top}
            y2={pad.top + plotH}
            className="plot-threshold"
          />
          <line
            x1={scaleX(0.5)}
            x2={scaleX(0.5)}
            y1={pad.top}
            y2={pad.top + plotH}
            className="plot-threshold"
          />
          {points.map((p, idx) => {
            const yVal = ys[idx] ?? 0;
            const isSelected = active?.gene_id === p.gene_id;
            return (
              <circle
                key={p.gene_id}
                cx={scaleX(p.log2fc)}
                cy={scaleY(yVal)}
                r={isSelected ? 5 : p.significant ? 3 : 2}
                className={isSelected ? "dot-selected" : p.significant ? "dot-sig" : "dot-nonsig"}
                onClick={() => setSelectedGene(p.gene_id)}
              >
                <title>
                  {`${p.gene_id}: log2FC=${p.log2fc.toFixed(3)}, p=${formatSci(p.p_value)}, q=${formatSci(p.q_value)}`}
                </title>
              </circle>
            );
          })}
          <text x={pad.left + plotW / 2} y={height - 10} textAnchor="middle" className="plot-label">
            log2 fold change (case vs control)
          </text>
          <text
            x={16}
            y={pad.top + plotH / 2}
            textAnchor="middle"
            transform={`rotate(-90 16 ${pad.top + plotH / 2})`}
            className="plot-label"
          >
            -log10(p-value)
          </text>
        </svg>
      </figure>
      {active !== undefined && (
        <p className="small muted">
          Selected: <strong>{active.gene_id}</strong> · log2FC={active.log2fc.toFixed(4)} ·
          moderated t={active.moderated_t.toFixed(4)} · p={formatSci(active.p_value)} · BH q=
          {formatSci(active.q_value)} ·{" "}
          {active.significant ? "Significant discovery" : "Below threshold"}
        </p>
      )}
    </div>
  );
}

export function LiveWorkbench({
  onStatusChange,
  onLiveUnavailable,
}: {
  readonly onStatusChange?: (status: LLMStatus | null) => void;
  readonly onLiveUnavailable?: () => void;
}) {
  const [llmStatus, setLlmStatus] = useState<LLMStatus | null>(null);
  const [showLlmPanel, setShowLlmPanel] = useState(false);
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [allowAlias, setAllowAlias] = useState(true);
  const [timeoutSec, setTimeoutSec] = useState(90);
  const [llmBusy, setLlmBusy] = useState(false);
  const [llmTest, setLlmTest] = useState<LLMTestResult | null>(null);
  const [llmError, setLlmError] = useState<string | null>(null);

  const [datasets, setDatasets] = useState<readonly DatasetSummary[]>([]);
  const [selectedDatasetId, setSelectedDatasetId] = useState<string>("");
  const [selectedAudit, setSelectedAudit] = useState<DatasetAudit | null>(null);
  const [showUpload, setShowUpload] = useState(true);
  const [dsName, setDsName] = useState("");
  const [discFile, setDiscFile] = useState<File | null>(null);
  const [lblFile, setLblFile] = useState<File | null>(null);
  const [holdFile, setHoldFile] = useState<File | null>(null);
  const [holdLblFile, setHoldLblFile] = useState<File | null>(null);
  const [orientation, setOrientation] = useState<"auto" | "samples_x_genes" | "genes_x_samples">(
    "auto",
  );
  const [labelColumn, setLabelColumn] = useState("");
  const [caseLabel, setCaseLabel] = useState("");
  const [controlLabel, setControlLabel] = useState("");
  const [subjectColumn, setSubjectColumn] = useState("");
  const [autoLog2, setAutoLog2] = useState(true);
  const [collapseEnsembl, setCollapseEnsembl] = useState(true);
  const [maxGenes, setMaxGenes] = useState(4000);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const [question, setQuestion] = useState("");
  const [pubmedQuery, setPubmedQuery] = useState("");
  const [outputLanguage, setOutputLanguage] = useState<"en" | "th">("en");
  const [maxPubmed, setMaxPubmed] = useState(6);
  const [useCovariates, setUseCovariates] = useState(true);
  const [acknowledged, setAcknowledged] = useState(false);
  const [runBusy, setRunBusy] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);

  const [runs, setRuns] = useState<readonly LiveRunSummary[]>([]);
  const [activeRun, setActiveRun] = useState<LiveRunView | null>(null);
  const [globalError, setGlobalError] = useState<string | null>(null);

  const loadDatasets = useCallback(async () => {
    const resp = await fetch("/api/live/datasets", { cache: "no-store" });
    if (!resp.ok) return;
    const list = datasetListSchema.parse(await resp.json());
    setDatasets(list);
    if (list.length > 0) {
      setSelectedDatasetId((prev) =>
        prev && list.some((d) => d.dataset_id === prev) ? prev : (list[0]?.dataset_id ?? ""),
      );
    }
  }, []);

  const loadRuns = useCallback(async () => {
    const resp = await fetch("/api/live/runs", { cache: "no-store" });
    if (!resp.ok) return;
    const list = runListSchema.parse(await resp.json());
    setRuns(list);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [llmResp, dsResp, runResp] = await Promise.all([
          fetch("/api/live/llm/status", { cache: "no-store" }),
          fetch("/api/live/datasets", { cache: "no-store" }),
          fetch("/api/live/runs", { cache: "no-store" }),
        ]);
        if (cancelled) return;
        if (llmResp.ok) {
          const parsed = llmStatusSchema.parse(await llmResp.json());
          setLlmStatus(parsed);
          onStatusChange?.(parsed);
          setBaseUrl((prev) => prev || parsed.base_url || parsed.presets[0]?.base_url || "");
          setModel((prev) => prev || parsed.model || parsed.presets[0]?.default_model || "");
          setAllowAlias(parsed.allow_model_alias);
          setTimeoutSec(parsed.timeout_seconds);
          if (!parsed.configured) setShowLlmPanel(true);
          setGlobalError(null);
        } else if (llmResp.status === 404) {
          onLiveUnavailable?.();
          return;
        } else {
          setGlobalError(await parseErrorMessage(llmResp));
        }
        if (dsResp.ok) {
          const list = datasetListSchema.parse(await dsResp.json());
          setDatasets(list);
          if (list.length > 0) {
            setSelectedDatasetId((prev) =>
              prev && list.some((d) => d.dataset_id === prev) ? prev : (list[0]?.dataset_id ?? ""),
            );
          }
        }
        if (runResp.ok) {
          setRuns(runListSchema.parse(await runResp.json()));
        }
      } catch (err) {
        if (!cancelled) {
          setGlobalError(err instanceof Error ? err.message : "Failed to reach backend API.");
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [onStatusChange, onLiveUnavailable]);

  useEffect(() => {
    if (!selectedDatasetId) return undefined;
    let cancelled = false;
    void (async () => {
      const resp = await fetch(`/api/live/datasets/${encodeURIComponent(selectedDatasetId)}`, {
        cache: "no-store",
      });
      if (!resp.ok || cancelled) return;
      const audit = datasetAuditSchema.parse(await resp.json());
      if (!cancelled) setSelectedAudit(audit);
    })();
    return () => {
      cancelled = true;
    };
  }, [selectedDatasetId]);

  useEffect(() => {
    if (activeRun === null || activeRun.status !== "running") return undefined;
    const timer = window.setInterval(() => {
      void (async () => {
        const resp = await fetch(`/api/live/runs/${encodeURIComponent(activeRun.run_id)}`, {
          cache: "no-store",
        });
        if (!resp.ok) return;
        const next = liveRunViewSchema.parse(await resp.json());
        setActiveRun(next);
        if (next.status !== "running") {
          void loadRuns();
        }
      })();
    }, 1200);
    return () => {
      window.clearInterval(timer);
    };
  }, [activeRun, loadRuns]);

  async function saveLlm(runTestAfter: boolean): Promise<void> {
    setLlmBusy(true);
    setLlmError(null);
    setLlmTest(null);
    try {
      const resp = await fetch("/api/live/llm/config", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          base_url: baseUrl.trim(),
          model: model.trim(),
          api_key: apiKey.trim() || null,
          allow_model_alias: allowAlias,
          timeout_seconds: timeoutSec,
        }),
      });
      if (!resp.ok) {
        setLlmError(await parseErrorMessage(resp));
        return;
      }
      const next = llmStatusSchema.parse(await resp.json());
      setLlmStatus(next);
      onStatusChange?.(next);
      setApiKey("");
      if (runTestAfter) {
        const tResp = await fetch("/api/live/llm/test", { method: "POST" });
        if (!tResp.ok) {
          setLlmError(await parseErrorMessage(tResp));
          return;
        }
        const tRes = llmTestSchema.parse(await tResp.json());
        setLlmTest(tRes);
        if (tRes.ok) setShowLlmPanel(false);
      }
    } finally {
      setLlmBusy(false);
    }
  }

  async function testOnly(): Promise<void> {
    setLlmBusy(true);
    setLlmError(null);
    setLlmTest(null);
    try {
      const tResp = await fetch("/api/live/llm/test", { method: "POST" });
      if (!tResp.ok) {
        setLlmError(await parseErrorMessage(tResp));
        return;
      }
      setLlmTest(llmTestSchema.parse(await tResp.json()));
    } finally {
      setLlmBusy(false);
    }
  }

  async function uploadDataset(): Promise<void> {
    if (discFile === null) {
      setUploadError("Please select a Discovery expression CSV/TSV file.");
      return;
    }
    setUploadBusy(true);
    setUploadError(null);
    try {
      const payload = {
        options: {
          name: dsName.trim() || discFile.name.replace(/\.(csv|tsv|txt)$/i, ""),
          orientation,
          label_column: labelColumn.trim() || null,
          case_label: caseLabel.trim() || null,
          control_label: controlLabel.trim() || null,
          subject_column: subjectColumn.trim() || null,
          auto_log2: autoLog2,
          collapse_ensembl_version: collapseEnsembl,
          max_genes: maxGenes,
        },
        discovery_filename: discFile.name,
        discovery_csv: await discFile.text(),
        labels_filename: lblFile?.name ?? null,
        labels_csv: lblFile ? await lblFile.text() : null,
        holdout_filename: holdFile?.name ?? null,
        holdout_csv: holdFile ? await holdFile.text() : null,
        holdout_labels_filename: holdLblFile?.name ?? null,
        holdout_labels_csv: holdLblFile ? await holdLblFile.text() : null,
      };
      const resp = await fetch("/api/live/datasets/upload", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        setUploadError(await parseErrorMessage(resp));
        return;
      }
      const audit = datasetAuditSchema.parse(await resp.json());
      await loadDatasets();
      setSelectedDatasetId(audit.dataset_id);
      setSelectedAudit(audit);
      setShowUpload(false);
      setDiscFile(null);
      setLblFile(null);
      setHoldFile(null);
      setHoldLblFile(null);
      setDsName("");
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Upload failed.");
    } finally {
      setUploadBusy(false);
    }
  }

  async function loadDemoDataset(): Promise<void> {
    setUploadBusy(true);
    setUploadError(null);
    try {
      const resp = await fetch("/api/live/datasets/demo", { method: "POST" });
      if (!resp.ok) {
        setUploadError(await parseErrorMessage(resp));
        return;
      }
      const audit = datasetAuditSchema.parse(await resp.json());
      await loadDatasets();
      setSelectedDatasetId(audit.dataset_id);
      setSelectedAudit(audit);
      setShowUpload(false);
    } finally {
      setUploadBusy(false);
    }
  }

  async function removeDataset(id: string): Promise<void> {
    const resp = await fetch(`/api/live/datasets/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!resp.ok) return;
    await loadDatasets();
    if (selectedDatasetId === id) {
      setSelectedDatasetId("");
      setSelectedAudit(null);
    }
  }

  async function startLiveRun(): Promise<void> {
    if (!selectedDatasetId || !question.trim() || !acknowledged) return;
    setRunBusy(true);
    setRunError(null);
    try {
      const resp = await fetch("/api/live/runs", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          dataset_id: selectedDatasetId,
          question: question.trim(),
          pubmed_query: pubmedQuery.trim() || null,
          output_language: outputLanguage,
          use_covariates: useCovariates,
          max_pubmed_results: maxPubmed,
        }),
      });
      if (!resp.ok) {
        setRunError(await parseErrorMessage(resp));
        return;
      }
      const view = liveRunViewSchema.parse(await resp.json());
      setActiveRun(view);
      await loadRuns();
    } finally {
      setRunBusy(false);
    }
  }

  async function openRun(id: string): Promise<void> {
    const resp = await fetch(`/api/live/runs/${encodeURIComponent(id)}`, { cache: "no-store" });
    if (!resp.ok) return;
    setActiveRun(liveRunViewSchema.parse(await resp.json()));
  }

  return (
    <section aria-labelledby="live-lab-heading" className="live-stack">
      <div className="live-hero">
        <div>
          <h1 id="live-lab-heading">Real Live AI &amp; Gene File Workbench</h1>
          <p className="muted">
            Zero scripted replies. Connects to your real OpenAI-compatible LLM (key stored locally
            in gitignored <code>.env</code>), runs NCBI PubMed search, empirical Bayes DE, BH FDR,
            200x cluster bootstrap, GSEA, Nemesis critique, and optional holdout replication on your
            uploaded CSV/TSV gene files.
          </p>
        </div>
        <div className="llm-badge-group">
          <span className={llmStatus?.configured ? "status-pill pill-ok" : "status-pill pill-warn"}>
            {llmStatus?.configured ? `Live LLM: ${llmStatus.model}` : "Live LLM: Not configured"}
          </span>
          <button type="button" onClick={() => setShowLlmPanel((prev) => !prev)}>
            {showLlmPanel ? "Hide LLM Settings" : "LLM Settings"}
          </button>
        </div>
      </div>

      {globalError !== null && (
        <div className="notice" role="alert">
          <strong>Backend unavailable</strong>
          <p>{globalError}</p>
        </div>
      )}

      {showLlmPanel && (
        <div className="live-card">
          <h2>LLM Provider Settings (saved locally to .env — never sent to GitHub)</h2>
          <div className="preset-row">
            {(llmStatus?.presets ?? []).map((preset) => (
              <button
                key={preset.id}
                type="button"
                className="preset-btn"
                onClick={() => {
                  setBaseUrl(preset.base_url);
                  setModel(preset.default_model);
                  setLlmTest(null);
                  setLlmError(null);
                }}
              >
                {preset.label}
              </button>
            ))}
          </div>
          <div className="field-pair">
            <div className="field">
              <label htmlFor="llm-base-url">OpenAI-compatible Base URL</label>
              <input
                id="llm-base-url"
                type="url"
                placeholder="https://generativelanguage.googleapis.com/v1beta/openai"
                value={baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="llm-model">Model ID</label>
              <input
                id="llm-model"
                type="text"
                placeholder="gemini-3.5-flash-lite"
                value={model}
                onChange={(event) => setModel(event.target.value)}
              />
            </div>
          </div>
          <div className="field-pair">
            <div className="field">
              <label htmlFor="llm-api-key">
                API Key{" "}
                {llmStatus?.api_key_set ? `(saved: ${llmStatus.api_key_hint})` : "(not set)"}
              </label>
              <input
                id="llm-api-key"
                type="password"
                autoComplete="off"
                placeholder={
                  llmStatus?.api_key_set
                    ? "Leave blank to keep saved key"
                    : "Paste API key (stored in local .env only)"
                }
                value={apiKey}
                onChange={(event) => setApiKey(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="llm-timeout">Timeout (seconds)</label>
              <input
                id="llm-timeout"
                type="number"
                min={5}
                max={600}
                value={timeoutSec}
                onChange={(event) => setTimeoutSec(Number(event.target.value) || 90)}
              />
            </div>
          </div>
          <label className="check">
            <input
              type="checkbox"
              checked={allowAlias}
              onChange={(event) => setAllowAlias(event.target.checked)}
            />
            Allow provider model aliases (records both requested &amp; returned model IDs)
          </label>
          <div className="action-row">
            <button
              type="button"
              className="primary"
              disabled={llmBusy || !baseUrl.trim() || !model.trim()}
              onClick={() => void saveLlm(true)}
            >
              {llmBusy ? "Saving & Testing..." : "Save & Test Live Connection"}
            </button>
            <button
              type="button"
              disabled={llmBusy || !baseUrl.trim() || !model.trim()}
              onClick={() => void saveLlm(false)}
            >
              Save Only
            </button>
            <button
              type="button"
              disabled={llmBusy || !llmStatus?.configured}
              onClick={() => void testOnly()}
            >
              Test Saved Connection
            </button>
          </div>
          {llmError !== null && (
            <div className="notice" role="alert">
              <p>{llmError}</p>
            </div>
          )}
          {llmTest !== null && (
            <output className={llmTest.ok ? "notice notice-ok" : "notice"}>
              <strong>{llmTest.ok ? "Live LLM Connected!" : "Connection Test Failed"}</strong>
              <p className="small">
                Requested: <code>{llmTest.requested_model}</code>
                {llmTest.returned_model ? ` · Returned: ${llmTest.returned_model}` : ""} ·{" "}
                {llmTest.latency_ms} ms
                {llmTest.input_tokens !== null
                  ? ` · Tokens: ${llmTest.input_tokens}+${llmTest.output_tokens ?? 0}`
                  : ""}
              </p>
              {llmTest.reply_preview && <p className="small">Reply: {llmTest.reply_preview}</p>}
              {llmTest.error && <p className="small">{llmTest.error}</p>}
            </output>
          )}
        </div>
      )}

      {/* Step 1: Gene Dataset Upload & Selection */}
      <div className="live-card">
        <div className="live-card-head">
          <h2>1. Gene Expression Dataset (CSV / TSV)</h2>
          <div className="action-row">
            <button type="button" onClick={() => setShowUpload((prev) => !prev)}>
              {showUpload ? "Hide Upload Form" : "Upload Gene File"}
            </button>
            <button type="button" disabled={uploadBusy} onClick={() => void loadDemoDataset()}>
              Load Synthetic dev-01 Demo
            </button>
          </div>
        </div>

        {showUpload && (
          <div className="upload-box">
            <p className="small muted">
              Upload a single CSV/TSV (samples × genes with a <code>label</code>/<code>group</code>{" "}
              column), OR upload an expression matrix + separate <code>labels.csv</code> (works with{" "}
              <code>features.csv</code> + <code>labels.csv</code> and <code>genes × samples</code>{" "}
              matrices). Add an optional holdout cohort for real independent validation.
            </p>
            <div className="field-pair">
              <div className="field">
                <label htmlFor="ds-name">Dataset Name</label>
                <input
                  id="ds-name"
                  type="text"
                  placeholder="e.g. LUAD RNA-seq (exp1_srr_only)"
                  value={dsName}
                  onChange={(event) => setDsName(event.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="ds-orient">Matrix Orientation</label>
                <select
                  id="ds-orient"
                  value={orientation}
                  onChange={(event) =>
                    setOrientation(
                      event.target.value === "samples_x_genes" ||
                        event.target.value === "genes_x_samples"
                        ? event.target.value
                        : "auto",
                    )
                  }
                >
                  <option value="auto">Auto-detect</option>
                  <option value="samples_x_genes">Samples × Genes (rows = samples)</option>
                  <option value="genes_x_samples">Genes × Samples (rows = genes)</option>
                </select>
              </div>
            </div>
            <div className="field-pair">
              <div className="field">
                <label htmlFor="file-disc">Discovery Expression CSV/TSV (required)</label>
                <input
                  id="file-disc"
                  type="file"
                  accept=".csv,.tsv,.txt"
                  onChange={(event) => setDiscFile(event.target.files?.[0] ?? null)}
                />
              </div>
              <div className="field">
                <label htmlFor="file-lbl">Discovery Labels/Metadata CSV/TSV (optional)</label>
                <input
                  id="file-lbl"
                  type="file"
                  accept=".csv,.tsv,.txt"
                  onChange={(event) => setLblFile(event.target.files?.[0] ?? null)}
                />
              </div>
            </div>
            <div className="field-pair">
              <div className="field">
                <label htmlFor="file-hold">Holdout Expression CSV/TSV (optional)</label>
                <input
                  id="file-hold"
                  type="file"
                  accept=".csv,.tsv,.txt"
                  onChange={(event) => setHoldFile(event.target.files?.[0] ?? null)}
                />
              </div>
              <div className="field">
                <label htmlFor="file-hold-lbl">Holdout Labels CSV/TSV (optional)</label>
                <input
                  id="file-hold-lbl"
                  type="file"
                  accept=".csv,.tsv,.txt"
                  onChange={(event) => setHoldLblFile(event.target.files?.[0] ?? null)}
                />
              </div>
            </div>
            <details>
              <summary className="small">
                Advanced parsing options (label/class/donor/transform)
              </summary>
              <div className="field-pair" style={{ marginTop: 12 }}>
                <div className="field">
                  <label htmlFor="opt-lbl-col">Label column name (optional)</label>
                  <input
                    id="opt-lbl-col"
                    type="text"
                    placeholder="auto (label, group, phenotype...)"
                    value={labelColumn}
                    onChange={(event) => setLabelColumn(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="opt-subj-col">Donor/Subject ID column (optional)</label>
                  <input
                    id="opt-subj-col"
                    type="text"
                    placeholder="auto (donor_id, subject_id...)"
                    value={subjectColumn}
                    onChange={(event) => setSubjectColumn(event.target.value)}
                  />
                </div>
              </div>
              <div className="field-pair">
                <div className="field">
                  <label htmlFor="opt-case">Case label (optional)</label>
                  <input
                    id="opt-case"
                    type="text"
                    placeholder="e.g. asthma or 1 or tumor"
                    value={caseLabel}
                    onChange={(event) => setCaseLabel(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="opt-ctrl">Control label (optional)</label>
                  <input
                    id="opt-ctrl"
                    type="text"
                    placeholder="e.g. control or 0 or normal"
                    value={controlLabel}
                    onChange={(event) => setControlLabel(event.target.value)}
                  />
                </div>
              </div>
              <div className="field-pair">
                <label className="check">
                  <input
                    type="checkbox"
                    checked={autoLog2}
                    onChange={(event) => setAutoLog2(event.target.checked)}
                  />
                  Auto apply log2(x+1) if large non-negative raw counts detected (max &gt; 50)
                </label>
                <label className="check">
                  <input
                    type="checkbox"
                    checked={collapseEnsembl}
                    onChange={(event) => setCollapseEnsembl(event.target.checked)}
                  />
                  Collapse Ensembl version suffixes (e.g. ENSG... .8 / .4 → base gene ID)
                </label>
                <div className="field">
                  <label htmlFor="opt-max-genes">Max top-variance genes</label>
                  <input
                    id="opt-max-genes"
                    type="number"
                    min={10}
                    max={10000}
                    value={maxGenes}
                    onChange={(event) => setMaxGenes(Number(event.target.value) || 4000)}
                  />
                </div>
              </div>
            </details>
            <div className="action-row">
              <button
                type="button"
                className="primary"
                disabled={uploadBusy || discFile === null}
                onClick={() => void uploadDataset()}
              >
                {uploadBusy ? "Parsing & Auditing..." : "Upload & Audit Dataset"}
              </button>
            </div>
            {uploadError !== null && (
              <div className="notice" role="alert">
                <p>{uploadError}</p>
              </div>
            )}
          </div>
        )}

        {datasets.length > 0 && (
          <div className="dataset-grid">
            {datasets.map((ds) => {
              const selected = ds.dataset_id === selectedDatasetId;
              return (
                <div
                  key={ds.dataset_id}
                  className={selected ? "dataset-item selected" : "dataset-item"}
                >
                  <div>
                    <div className="item-title-row">
                      <strong>{ds.name}</strong>
                      <span className={ds.source_kind === "upload" ? "tag-real" : "tag-demo"}>
                        {ds.source_kind === "upload" ? "USER FILE" : "SYNTHETIC DEMO"}
                      </span>
                    </div>
                    <p className="small muted">
                      {ds.n_samples} samples ({ds.n_case} {ds.case_label} vs {ds.n_control}{" "}
                      {ds.control_label}) · {ds.n_genes_used} genes · {ds.gene_id_style} ·{" "}
                      {ds.has_holdout ? "Holdout attached" : "Discovery only"}
                    </p>
                  </div>
                  <div className="action-row">
                    <button
                      type="button"
                      onClick={() => setSelectedDatasetId(ds.dataset_id)}
                      aria-pressed={selected}
                    >
                      {selected ? "Selected" : "Use"}
                    </button>
                    <button type="button" onClick={() => void removeDataset(ds.dataset_id)}>
                      Delete
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {selectedAudit !== null && selectedAudit.dataset_id === selectedDatasetId && (
          <div className="audit-summary">
            <p className="small">
              <strong>Selected dataset audit:</strong> {selectedAudit.discovery_filename}
              {selectedAudit.labels_filename ? ` + ${selectedAudit.labels_filename}` : ""} ·
              Orientation: <code>{selectedAudit.discovery.orientation_used}</code> · Transform:{" "}
              <code>{selectedAudit.discovery.transform_applied}</code> · Covariates:{" "}
              <code>
                {selectedAudit.discovery.detected_covariates.length > 0
                  ? selectedAudit.discovery.detected_covariates.join(", ")
                  : "none"}
              </code>{" "}
              {selectedAudit.discovery.ensembl_versions_collapsed > 0
                ? ` · Ensembl collapsed: ${selectedAudit.discovery.ensembl_versions_collapsed}`
                : ""}{" "}
              · SHA-256: <code>{selectedAudit.discovery_sha256.slice(0, 12)}…</code>
            </p>
            <p className="small muted">
              Sample genes: {selectedAudit.discovery.sample_genes.join(", ")}
            </p>
            {selectedAudit.discovery.warnings.length > 0 && (
              <ul className="warn-list small">
                {selectedAudit.discovery.warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>

      {/* Step 2: Question & Real Execution */}
      <div className="live-card">
        <h2>2. Ask Your Research Question (Thai or English)</h2>
        <div className="field">
          <label htmlFor="live-question">Research question</label>
          <textarea
            id="live-question"
            rows={3}
            maxLength={2000}
            placeholder="e.g. Which genes differ most strongly between case and control groups, and do the top-10 candidates replicate in the holdout cohort?"
            value={question}
            onChange={(event) => setQuestion(event.target.value)}
          />
        </div>
        <div className="field">
          <label htmlFor="live-pubmed">Custom PubMed search query (optional)</label>
          <input
            id="live-pubmed"
            type="text"
            placeholder="Leave blank to let ARCHIVIST LLM write the query"
            value={pubmedQuery}
            onChange={(event) => setPubmedQuery(event.target.value)}
          />
        </div>
        <div className="field-pair">
          <div className="field">
            <label htmlFor="live-lang">Report language</label>
            <select
              id="live-lang"
              value={outputLanguage}
              onChange={(event) => setOutputLanguage(event.target.value === "th" ? "th" : "en")}
            >
              <option value="en">English (Default)</option>
              <option value="th">ไทย (Thai)</option>
            </select>
          </div>
          <div className="field">
            <label htmlFor="live-max-pm">Max PubMed papers (0–10)</label>
            <input
              id="live-max-pm"
              type="number"
              min={0}
              max={10}
              value={maxPubmed}
              onChange={(event) =>
                setMaxPubmed(Math.max(0, Math.min(10, Number(event.target.value))))
              }
            />
          </div>
        </div>
        <label className="check">
          <input
            type="checkbox"
            checked={useCovariates}
            onChange={(event) => setUseCovariates(event.target.checked)}
          />
          Adjust DE model for detected numeric/binary covariates (batch, smoking, sex, age)
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={acknowledged}
            onChange={(event) => setAcknowledged(event.target.checked)}
          />
          I confirm this data contains no patient PII/EHR and results are for research only (not
          medical advice).
        </label>
        <div className="action-row">
          <button
            type="button"
            className="primary"
            disabled={
              runBusy ||
              !llmStatus?.configured ||
              !selectedDatasetId ||
              !question.trim() ||
              !acknowledged ||
              activeRun?.status === "running"
            }
            onClick={() => void startLiveRun()}
          >
            {runBusy || activeRun?.status === "running"
              ? "Running Real Multi-Agent Analysis..."
              : "Run Real Multi-Agent Analysis"}
          </button>
          {!llmStatus?.configured && (
            <span className="small muted">
              Configure your LLM key above first (no scripted fallback).
            </span>
          )}
        </div>
        {runError !== null && (
          <div className="notice" role="alert">
            <p>{runError}</p>
          </div>
        )}
      </div>

      {/* Step 3: Live Progress & Results */}
      {activeRun !== null && (
        <div className="live-card">
          <div className="live-card-head">
            <div>
              <h2>3. Live Run: {activeRun.run_id}</h2>
              <p className="small muted">
                Status: <strong>{activeRun.status.toUpperCase()}</strong> · Provider:{" "}
                <strong>LIVE</strong> · Requested model: <code>{activeRun.model_requested}</code>
                {activeRun.models_returned.length > 0
                  ? ` · Returned: ${activeRun.models_returned.join(", ")}`
                  : ""}{" "}
                · Tokens: {activeRun.total_input_tokens} in + {activeRun.total_output_tokens} out
              </p>
            </div>
            <a
              className="button-link"
              href={`/api/live/runs/${encodeURIComponent(activeRun.run_id)}/export`}
            >
              Export Full JSON Audit
            </a>
          </div>

          <ol className="phases live-phases">
            {activeRun.phases.map((p) => (
              <li key={p.phase} className={`phase-${p.status}`}>
                <strong>{p.phase}</strong>
                <span className="small">
                  {p.status}
                  {p.elapsed_ms > 0 ? ` · ${(p.elapsed_ms / 1000).toFixed(1)}s` : ""}
                </span>
                {p.detail && <span className="small muted phase-detail">{p.detail}</span>}
              </li>
            ))}
          </ol>

          {activeRun.error !== null && (
            <div className="notice" role="alert">
              <strong>Run stopped</strong>
              <p>{activeRun.error}</p>
            </div>
          )}

          {activeRun.verification !== null && (
            <output className={activeRun.verification.passed ? "notice notice-ok" : "notice"}>
              <strong>
                Citation &amp; Safety Check:{" "}
                {activeRun.verification.passed ? "PASSED" : "WARNINGS DETECTED"}
              </strong>
              <p className="small">
                PMIDs verified: {activeRun.verification.verified_pmids.length}/
                {activeRun.verification.cited_pmids.length} · Top genes mentioned:{" "}
                {activeRun.verification.referenced_top_genes.length} · Policy clean:{" "}
                {activeRun.verification.policy_clean ? "Yes" : "No"}
              </p>
              {activeRun.verification.notes.map((n) => (
                <p key={n} className="small">
                  {n}
                </p>
              ))}
            </output>
          )}

          {activeRun.report_markdown && (
            <div className="report-box">
              <h3>AI Synthesis Report (grounded in real computation &amp; PubMed)</h3>
              <MarkdownReport text={activeRun.report_markdown} />
            </div>
          )}

          {activeRun.volcano.length > 0 && <LiveVolcano points={activeRun.volcano} />}

          {activeRun.candidates.length > 0 && (
            <div className="table-wrap">
              <h3>
                Locked Top-{activeRun.candidates.length} Candidates ({activeRun.n_significant_genes}{" "}
                significant / {activeRun.n_genes_tested} tested · bootstrap on{" "}
                {activeRun.bootstrap_gene_count} genes)
              </h3>
              <table>
                <thead>
                  <tr>
                    <th>Gene</th>
                    <th>Dir</th>
                    <th>log2FC</th>
                    <th>mod. t</th>
                    <th>p-value</th>
                    <th>BH q</th>
                    <th>95% CI</th>
                    <th>Boot B</th>
                    <th>S(g)</th>
                  </tr>
                </thead>
                <tbody>
                  {activeRun.candidates.map((c) => (
                    <tr key={c.gene_id}>
                      <td>
                        <strong>{c.gene_id}</strong>
                        {c.gene_symbol ? <span className="muted"> ({c.gene_symbol})</span> : null}
                      </td>
                      <td>{c.direction}</td>
                      <td>{c.log2fc.toFixed(4)}</td>
                      <td>{c.moderated_t.toFixed(3)}</td>
                      <td>{formatSci(c.p_value)}</td>
                      <td>{formatSci(c.q_value)}</td>
                      <td>
                        [{c.ci_low.toFixed(3)}, {c.ci_high.toFixed(3)}]
                      </td>
                      <td>{c.bootstrap_b !== null ? c.bootstrap_b.toFixed(3) : "—"}</td>
                      <td>{c.score_s.toFixed(3)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {activeRun.holdout !== null && (
            <div className="table-wrap">
              <h3>
                Holdout Replication:{" "}
                <span className="holdout-badge">{activeRun.holdout.status.toUpperCase()}</span>
              </h3>
              <p className="small muted">{activeRun.holdout.detail}</p>
              {activeRun.holdout.genes.length > 0 && (
                <table>
                  <thead>
                    <tr>
                      <th>Gene</th>
                      <th>Disc. Dir</th>
                      <th>Measurable</th>
                      <th>Holdout log2FC</th>
                      <th>p-value</th>
                      <th>BH q</th>
                      <th>Dir Match</th>
                      <th>Pass</th>
                    </tr>
                  </thead>
                  <tbody>
                    {activeRun.holdout.genes.map((g) => {
                      const sym = activeRun.candidates.find(
                        (c) => c.gene_id === g.gene_id,
                      )?.gene_symbol;
                      return (
                        <tr key={g.gene_id}>
                          <td>
                            {g.gene_id}
                            {sym ? <span className="muted"> ({sym})</span> : null}
                          </td>
                          <td>{g.discovery_direction}</td>
                          <td>{g.measurable ? "Yes" : "No"}</td>
                          <td>{g.log2fc !== null ? g.log2fc.toFixed(4) : "—"}</td>
                          <td>{g.p_value !== null ? formatSci(g.p_value) : "—"}</td>
                          <td>{g.q_value_bh !== null ? formatSci(g.q_value_bh) : "—"}</td>
                          <td>
                            {g.direction_match === null ? "—" : g.direction_match ? "Yes" : "No"}
                          </td>
                          <td>
                            {g.passes_with_flags ? "Pass" : g.passes_stat_only ? "Stat only" : "No"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          )}

          {activeRun.gsea_status && (
            <div className="table-wrap">
              <h3>GSEA Pathways</h3>
              <p className="small muted">{activeRun.gsea_status}</p>
              {activeRun.gsea_pathways.length > 0 && (
                <table>
                  <thead>
                    <tr>
                      <th>Pathway</th>
                      <th>Overlap</th>
                      <th>ES</th>
                      <th>NES</th>
                      <th>p-value</th>
                      <th>BH q</th>
                    </tr>
                  </thead>
                  <tbody>
                    {activeRun.gsea_pathways.map((p) => (
                      <tr key={p.pathway_id}>
                        <td>{p.pathway_id}</td>
                        <td>{p.overlap_count}</td>
                        <td>{p.es.toFixed(4)}</td>
                        <td>{p.nes.toFixed(4)}</td>
                        <td>{formatSci(p.p_value)}</td>
                        <td>{formatSci(p.q_value)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          )}

          {(activeRun.hypotheses.length > 0 ||
            activeRun.nemesis_concerns.length > 0 ||
            activeRun.biologist_notes) && (
            <div className="field-pair">
              <div className="mini-panel">
                <h3>Biologist Audit &amp; Hypotheses</h3>
                {activeRun.biologist_notes && (
                  <pre className="small report-pre">{activeRun.biologist_notes}</pre>
                )}
                {activeRun.hypotheses.length > 0 && (
                  <ul className="small">
                    {activeRun.hypotheses.map((h) => (
                      <li key={h}>{h}</li>
                    ))}
                  </ul>
                )}
              </div>
              <div className="mini-panel">
                <h3>NEMESIS Critic Concerns</h3>
                {activeRun.nemesis_concerns.length > 0 ? (
                  <ul className="small">
                    {activeRun.nemesis_concerns.map((c) => (
                      <li key={c}>{c}</li>
                    ))}
                  </ul>
                ) : (
                  <p className="small muted">No concerns recorded yet.</p>
                )}
              </div>
            </div>
          )}

          <div className="mini-panel">
            <h3>Retrieved PubMed Literature ({activeRun.papers.length})</h3>
            {activeRun.pubmed_query_used && (
              <p className="small muted">
                Query: <code>{activeRun.pubmed_query_used}</code>
              </p>
            )}
            {activeRun.pubmed_queries_tried.length > 1 && (
              <p className="small muted">
                Queries tried ({activeRun.pubmed_queries_tried.length}):{" "}
                {activeRun.pubmed_queries_tried.join(" → ")}
              </p>
            )}
            {activeRun.resolved_gene_symbols.length > 0 && (
              <p className="small muted">
                Ensembl symbols:{" "}
                {activeRun.resolved_gene_symbols.map((r) => `${r.base_id}→${r.symbol}`).join(", ")}
              </p>
            )}
            {activeRun.pubmed_error && <p className="small">{activeRun.pubmed_error}</p>}
            {activeRun.papers.length > 0 ? (
              <ul className="paper-list small">
                {activeRun.papers.map((p) => (
                  <li key={p.pmid}>
                    <a href={p.url} target="_blank" rel="noreferrer">
                      PMID:{p.pmid} — {p.title}
                    </a>{" "}
                    <span className="muted">
                      ({p.journal} {p.year})
                    </span>
                    {p.abstract_snippet && <p className="muted">{p.abstract_snippet}</p>}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="small muted">No PubMed articles returned.</p>
            )}
          </div>

          {activeRun.llm_traces.length > 0 && (
            <details>
              <summary className="small">
                Raw LLM Audit Trail ({activeRun.llm_traces.length} real API calls)
              </summary>
              <div className="trace-list">
                {activeRun.llm_traces.map((t, idx) => (
                  <div key={`${t.phase}-${t.role}-${idx}`} className="trace-item">
                    <p className="small">
                      <strong>{t.phase}</strong> · {t.role} · requested=
                      <code>{t.requested_model}</code> · returned=
                      <code>{t.returned_model ?? "none"}</code> · {t.input_tokens}+{t.output_tokens}{" "}
                      tok · {t.latency_ms} ms
                    </p>
                    <pre className="small report-pre">{t.response_text}</pre>
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>
      )}

      {/* Run History */}
      {runs.length > 0 && (
        <div className="live-card">
          <h2>Recent Live Runs</h2>
          <div className="dataset-grid">
            {runs.map((r) => (
              <div key={r.run_id} className="dataset-item">
                <div>
                  <strong>{r.question}</strong>
                  <p className="small muted">
                    {r.status.toUpperCase()} · {r.dataset_name} ({r.source_kind}) ·{" "}
                    {r.model_requested} · {r.n_significant_genes} DE · holdout: {r.holdout_status} ·{" "}
                    {r.total_tokens} tok
                  </p>
                </div>
                <button type="button" onClick={() => void openRun(r.run_id)}>
                  Open
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
