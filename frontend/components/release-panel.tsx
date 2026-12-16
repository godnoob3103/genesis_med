"use client";

import { useEffect, useRef, useState } from "react";
import type { Release, RunId } from "../lib/contracts";
import { digest, RequestFault, runPath } from "../lib/contracts";
import { http, requestFault } from "../lib/http";

export function ReleasePanel({
  id,
  release,
  hashes,
}: {
  readonly id: RunId;
  readonly release: Release;
  readonly hashes: readonly { readonly source: string; readonly hash: string | null }[];
}) {
  const [busy, setBusy] = useState(false);
  const [fault, setFault] = useState<string | null>(null);
  const [downloadHash, setDownloadHash] = useState<string | null>(null);
  const download = useRef<AbortController | null>(null);
  const objectUrl = useRef<string | null>(null);
  const expected = release.decision.release_sha256;
  const consistent = hashes.every((entry) => entry.hash === expected);
  useEffect(
    () => () => {
      download.current?.abort();
      if (objectUrl.current !== null) URL.revokeObjectURL(objectUrl.current);
    },
    [],
  );

  async function save(): Promise<void> {
    if (download.current !== null || !consistent || !release.decision.allowed) return;
    const controller = new AbortController();
    download.current = controller;
    setBusy(true);
    setFault(null);
    setDownloadHash(null);
    try {
      const response = await http(runPath(id, "bundle"), {
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30_000)]),
        timeout: 30_000,
        totalTimeout: 30_000,
      });
      const source = digest.safeParse(response.headers.get("x-release-sha256"));
      const archive = digest.safeParse(response.headers.get("x-bundle-sha256"));
      if (
        !source.success ||
        source.data !== expected ||
        !archive.success ||
        response.headers.get("x-run-mode") !== "PERSISTED" ||
        response.headers.get("content-type")?.split(";")[0] !== "application/zip"
      ) {
        throw new RequestFault("bundle-provenance-mismatch");
      }
      const bytes = await response.arrayBuffer();
      const signature = new Uint8Array(bytes, 0, Math.min(4, bytes.byteLength));
      if (signature[0] !== 80 || signature[1] !== 75 || signature[2] !== 3 || signature[3] !== 4) {
        throw new RequestFault("bundle-is-not-a-zip");
      }
      const calculated = Array.from(
        new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
        (byte) => byte.toString(16).padStart(2, "0"),
      ).join("");
      if (calculated !== archive.data) throw new RequestFault("bundle-byte-hash-mismatch");
      if (controller.signal.aborted) return;
      if (objectUrl.current !== null) URL.revokeObjectURL(objectUrl.current);
      const url = URL.createObjectURL(new Blob([bytes], { type: "application/zip" }));
      objectUrl.current = url;
      const link = document.createElement("a");
      link.href = url;
      link.download = "reproducibility.zip";
      link.click();
      setDownloadHash(calculated);
    } catch (error) {
      const failure = requestFault(error);
      if (!controller.signal.aborted) setFault(failure.code);
    } finally {
      download.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return (
    <section aria-labelledby="release-heading">
      <h2 id="release-heading">Reproducibility and release</h2>
      <p>
        <strong>
          {release.decision.allowed
            ? "Publication allowed by the persisted validator decision"
            : "Publication denied by the persisted validator decision"}
        </strong>
      </p>
      <dl className="facts">
        <div>
          <dt>Release decision SHA256</dt>
          <dd data-testid="release-hash">{expected}</dd>
        </div>
        <div>
          <dt>Policy SHA256</dt>
          <dd>{release.policy_sha256}</dd>
        </div>
        <div>
          <dt>Source snapshot SHA256</dt>
          <dd>{release.snapshot_sha256}</dd>
        </div>
      </dl>
      <details>
        <summary>Release agreement across sources</summary>
        <ul className="graph-edges">
          {hashes.map((entry) => (
            <li key={entry.source}>
              {entry.source}:{" "}
              {entry.hash === null
                ? "Not available; agreement unknown"
                : entry.hash === expected
                  ? "Matches persisted release"
                  : "MISMATCH"}
              <span className="small wrap"> {entry.hash}</span>
            </li>
          ))}
        </ul>
      </details>
      {!consistent && (
        <p className="notice" role="alert">
          Release agreement is incomplete or inconsistent. Download is unavailable until every
          required source agrees. Reconnect to read the durable sources again.
        </p>
      )}
      <ul>
        {release.decision.reasons.map((reason, index) => (
          <li key={`${reason.code}:${index}`}>
            {reason.code}: {reason.message}
          </li>
        ))}
      </ul>
      <details>
        <summary>Validator claim checks and exact decision</summary>
        <pre>{JSON.stringify(release, null, 2)}</pre>
      </details>
      <div className="download">
        <button
          className="primary"
          disabled={busy || !consistent || !release.decision.allowed}
          onClick={() => {
            void save();
          }}
        >
          {busy ? "Verifying ZIP bytes" : "Download reproducibility ZIP"}
        </button>
        <p className="small muted">
          The download checks the source release, ZIP signature and SHA256 of the received archive
          before saving.
        </p>
        {fault !== null && (
          <p className="notice" role="alert">
            Download failed: {fault}. No archive was saved.
          </p>
        )}
        {downloadHash !== null && (
          <p className="wrap">
            <output>
              Verified ZIP SHA256: <span data-testid="download-hash">{downloadHash}</span>
            </output>
          </p>
        )}
      </div>
    </section>
  );
}
