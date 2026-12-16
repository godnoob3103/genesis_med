"use client";

import { useState } from "react";
import type { Evidence } from "../lib/contracts";

export function EvidenceGraph({ evidence }: { readonly evidence: Evidence }) {
  const nodes = [
    ...evidence.tools.map((value, index) => ({
      key: `tool:${value.tool_run_id}`,
      id: value.tool_run_id,
      kind: "Tool",
      x: 120,
      y: 54 + index * 58,
      value,
    })),
    ...evidence.evidence.map((value, index) => ({
      key: `evidence:${value.evidence_id}`,
      id: value.evidence_id,
      kind: "Evidence",
      x: 380,
      y: 54 + index * 58,
      value,
    })),
    ...evidence.claims.map((value, index) => ({
      key: `claim:${value.claim_id}`,
      id: value.claim_id,
      kind: "Claim",
      x: 640,
      y: 54 + index * 58,
      value,
    })),
  ];
  const [selection, setSelection] = useState(nodes[0]?.key ?? "");
  const selected = nodes.find((node) => node.key === selection);
  const height =
    100 + Math.max(evidence.tools.length, evidence.evidence.length, evidence.claims.length) * 58;
  const connections = [
    ...new Map(
      evidence.edges.map(
        (edge) => [JSON.stringify([edge.kind, edge.from, edge.to]), edge] as const,
      ),
    ),
  ].map(([key, edge]) => ({
    key,
    ...edge,
    source: nodes.find(
      (node) => node.key === `${edge.kind === "produced" ? "tool" : "evidence"}:${edge.from}`,
    ),
    target: nodes.find(
      (node) => node.key === `${edge.kind === "produced" ? "evidence" : "claim"}:${edge.to}`,
    ),
  }));
  return (
    <section aria-labelledby="evidence-heading">
      <h2 id="evidence-heading">Evidence graph</h2>
      <p>Tools produce evidence; evidence grounds claims.</p>
      <p>Select a node for its recorded content, hashes and connections.</p>
      <p>On narrow screens, scroll the diagram horizontally.</p>
      {connections.some((edge) => edge.source === undefined || edge.target === undefined) && (
        <p className="notice" role="alert">
          The published graph contains a connection with an unavailable endpoint.
        </p>
      )}
      {nodes.length === 0 ? (
        <p>No evidence nodes have been committed for this run.</p>
      ) : (
        <>
          <div
            className="table-scroll"
            role="region"
            aria-label="Evidence graph diagram"
            tabIndex={0}
          >
            <svg
              className="chart"
              viewBox={`0 0 760 ${height}`}
              role="img"
              aria-label="Tool to evidence to claim graph. Selectable nodes and connections follow below."
            >
              <text x="40" y="22">
                Tools
              </text>
              <text x="300" y="22">
                Evidence
              </text>
              <text x="560" y="22">
                Claims
              </text>
              {connections.map((edge) =>
                edge.source !== undefined && edge.target !== undefined ? (
                  <line
                    key={edge.key}
                    x1={edge.source.x + 80}
                    y1={edge.source.y}
                    x2={edge.target.x - 80}
                    y2={edge.target.y}
                  />
                ) : null,
              )}
              {nodes.map((node) => (
                <g key={node.key}>
                  <rect
                    x={node.x - 80}
                    y={node.y - 18}
                    width="160"
                    height="36"
                    fill="var(--cds-background)"
                    stroke={node.key === selection ? "var(--cds-link)" : "var(--cds-border)"}
                  />
                  <text x={node.x} y={node.y + 5} textAnchor="middle">
                    {node.id.length > 18 ? `${node.id.slice(0, 15)}…` : node.id}
                  </text>
                  <title>
                    {node.kind}: {node.id}
                  </title>
                </g>
              ))}
            </svg>
          </div>
          <div className="graph-grid">
            <ul className="graph-nodes" aria-label="Evidence graph nodes">
              {nodes.map((node) => (
                <li key={node.key}>
                  <button
                    aria-pressed={node.key === selection}
                    onClick={() => setSelection(node.key)}
                  >
                    {node.kind}: {node.id}
                  </button>
                </li>
              ))}
            </ul>
            <div className="graph-detail" aria-live="polite">
              {selected !== undefined && (
                <>
                  <h3 className="wrap">
                    {selected.kind}: {selected.id}
                  </h3>
                  <pre data-testid="evidence-node-detail">
                    {JSON.stringify(selected.value, null, 2)}
                  </pre>
                  <h3>Connections</h3>
                  <ul className="graph-edges">
                    {connections
                      .filter(
                        (edge) => edge.source?.key === selection || edge.target?.key === selection,
                      )
                      .map((edge) => (
                        <li key={edge.key}>
                          {edge.source?.kind} {edge.from} → {edge.kind} → {edge.target?.kind}{" "}
                          {edge.to}
                        </li>
                      ))}
                  </ul>
                </>
              )}
            </div>
          </div>
        </>
      )}
    </section>
  );
}
