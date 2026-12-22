"use client";

import type { ReactNode } from "react";

const INLINE_TOKEN_RE = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*\n]+\*|PMID:\s*[1-9][0-9]{5,8})/g;

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const parts: ReactNode[] = [];
  let cursor = 0;
  let tokenIdx = 0;
  for (const match of text.matchAll(INLINE_TOKEN_RE)) {
    const start = match.index;
    if (start > cursor) {
      parts.push(text.slice(cursor, start));
    }
    const token = match[0];
    const key = `${keyPrefix}-t-${tokenIdx}`;
    tokenIdx += 1;
    if (token.startsWith("**") && token.endsWith("**")) {
      parts.push(<strong key={key}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith("`") && token.endsWith("`")) {
      parts.push(<code key={key}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      parts.push(<em key={key}>{token.slice(1, -1)}</em>);
    } else if (/^PMID:/i.test(token)) {
      const pmid = token.replace(/^PMID:\s*/i, "").trim();
      parts.push(
        <a
          key={key}
          href={`https://pubmed.ncbi.nlm.nih.gov/${encodeURIComponent(pmid)}/`}
          target="_blank"
          rel="noreferrer"
        >
          PMID:{pmid}
        </a>,
      );
    } else {
      parts.push(token);
    }
    cursor = start + token.length;
  }
  if (cursor < text.length) {
    parts.push(text.slice(cursor));
  }
  return parts;
}

export function MarkdownReport({ text }: { readonly text: string }) {
  const blocks: ReactNode[] = [];
  const lines = text.replaceAll("\r\n", "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i] ?? "";
    const trimmed = raw.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    if (/^-{3,}$/.test(trimmed)) {
      blocks.push(<hr key={`hr-${i}`} className="md-rule" />);
      i += 1;
      continue;
    }
    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (headingMatch !== null) {
      const level = (headingMatch[1] ?? "###").length;
      const content = renderInline(headingMatch[2] ?? "", `h-${i}`);
      if (level <= 2) blocks.push(<h3 key={`h-${i}`}>{content}</h3>);
      else blocks.push(<h4 key={`h-${i}`}>{content}</h4>);
      i += 1;
      continue;
    }
    if (/^[-*]\s+/.test(trimmed)) {
      const items: ReactNode[] = [];
      const startIdx = i;
      while (i < lines.length && /^[-*]\s+/.test((lines[i] ?? "").trim())) {
        const itemText = (lines[i] ?? "").trim().replace(/^[-*]\s+/, "");
        items.push(<li key={`ul-${i}`}>{renderInline(itemText, `uli-${i}`)}</li>);
        i += 1;
      }
      blocks.push(<ul key={`ulgrp-${startIdx}`}>{items}</ul>);
      continue;
    }
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: ReactNode[] = [];
      const startIdx = i;
      while (i < lines.length && /^\d+\.\s+/.test((lines[i] ?? "").trim())) {
        const itemText = (lines[i] ?? "").trim().replace(/^\d+\.\s+/, "");
        items.push(<li key={`ol-${i}`}>{renderInline(itemText, `oli-${i}`)}</li>);
        i += 1;
      }
      blocks.push(<ol key={`olgrp-${startIdx}`}>{items}</ol>);
      continue;
    }
    const paraLines: string[] = [];
    const startIdx = i;
    while (
      i < lines.length &&
      (lines[i] ?? "").trim() !== "" &&
      !/^(#{1,4}\s+|[-*]\s+|\d+\.\s+|-{3,}$)/.test((lines[i] ?? "").trim())
    ) {
      paraLines.push((lines[i] ?? "").trim());
      i += 1;
    }
    blocks.push(<p key={`p-${startIdx}`}>{renderInline(paraLines.join(" "), `pi-${startIdx}`)}</p>);
  }

  return <div className="md-report">{blocks}</div>;
}
