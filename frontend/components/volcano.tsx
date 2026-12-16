"use client";

import { useState } from "react";
import type { Statistics } from "../lib/science";
import { number } from "../lib/science";

export function Volcano({ statistics }: { readonly statistics: Statistics }) {
  const [selection, setSelection] = useState(statistics.genes[0]?.gene_id ?? "");
  const selected = statistics.genes.find((gene) => gene.gene_id === selection);
  const finite = statistics.genes.filter((gene) => gene.p_value > 0);
  const extent = Math.max(1, ...finite.map((gene) => Math.abs(gene.beta)));
  const maximum = Math.max(1, ...finite.map((gene) => -Math.log10(gene.p_value)));
  return (
    <section aria-labelledby="volcano-heading">
      <h2 id="volcano-heading">Discovery volcano</h2>
      <p>All published discovery genes: log2 fold change versus −log10(p).</p>
      <p>Select a gene for exact values below. Scroll horizontally on narrow screens.</p>
      <div className="table-scroll" role="region" aria-label="Discovery volcano plot" tabIndex={0}>
        <svg
          className="chart"
          viewBox="0 0 760 390"
          role="img"
          aria-label="Discovery volcano plot; the gene selector and exact values provide a text alternative"
        >
          <line x1="64" y1="324" x2="728" y2="324" />
          <line x1="396" y1="24" x2="396" y2="324" />
          <text x="64" y="350">
            {(-extent).toPrecision(3)}
          </text>
          <text x="388" y="350">
            0
          </text>
          <text x="680" y="350">
            {extent.toPrecision(3)}
          </text>
          <text x="18" y="34">
            {maximum.toPrecision(3)}
          </text>
          <text x="22" y="324">
            0
          </text>
          <text x="320" y="380">
            log2 fold change
          </text>
          <text x="64" y="20">
            −log10(p)
          </text>
          {finite.map((gene) => (
            <circle
              key={gene.gene_id}
              cx={396 + (gene.beta / extent) * 320}
              cy={324 + (Math.log10(gene.p_value) / maximum) * 280}
              r={gene.gene_id === selection ? 6 : 4}
              className={gene.gene_id === selection ? "selected" : undefined}
            >
              <title>
                {gene.gene_id}: log2FC {gene.beta}; p {gene.p_value}; q {gene.q_value}
              </title>
            </circle>
          ))}
        </svg>
      </div>
      {finite.length !== statistics.genes.length && (
        <p className="small">
          Zero p-values are retained in the exact data and excluded from the logarithmic plot; no
          substitute value is assigned.
        </p>
      )}
      <div className="field gene-selector">
        <label htmlFor="gene-selection">Inspect discovery gene</label>
        <select
          id="gene-selection"
          value={selection}
          onChange={(event) => setSelection(event.target.value)}
        >
          {statistics.genes.map((gene) => (
            <option key={gene.gene_id}>{gene.gene_id}</option>
          ))}
        </select>
      </div>
      {selected !== undefined && (
        <dl className="facts" aria-label="Selected discovery gene">
          <div>
            <dt>Gene</dt>
            <dd>{selected.gene_id}</dd>
          </div>
          <div>
            <dt>log2 fold change</dt>
            <dd>{number(selected.beta)}</dd>
          </div>
          <div>
            <dt>p / BH q</dt>
            <dd>
              {number(selected.p_value)} / {number(selected.q_value)}
            </dd>
          </div>
          <div>
            <dt>Discovery confidence interval</dt>
            <dd>
              [{number(selected.ci_low)}, {number(selected.ci_high)}]
            </dd>
          </div>
        </dl>
      )}
      <details>
        <summary>Discovery family and exclusions</summary>
        <p>
          BH family: {statistics.family_size}. Dropped covariates:{" "}
          {statistics.dropped_covariates.join(", ") || "None"}.
        </p>
        <ul>
          {statistics.exclusions.map((gene) => (
            <li key={gene.gene_id}>
              {gene.gene_id}: {gene.reason}
            </li>
          ))}
        </ul>
        <pre>{JSON.stringify(statistics.genes, null, 2)}</pre>
      </details>
    </section>
  );
}
