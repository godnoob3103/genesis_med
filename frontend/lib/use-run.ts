"use client";

import { useEffect, useRef, useState } from "react";
import type { Remote, Run, RunId } from "./contracts";
import { RequestFault, runPath, runSchema } from "./contracts";
import { http, request, requestFault } from "./http";
import { readEvents } from "./events";
import type { EventReceipt } from "./events";

export function useRun(id: RunId, initial: Run | null, authorizing: boolean) {
  const [remote, setRemote] = useState<Remote<Run>>(
    initial === null ? { kind: "pending" } : { kind: "ready", value: initial },
  );
  const [revision, setRevision] = useState(0);
  const [eventFault, setEventFault] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<EventReceipt>({
    cursor: 0,
    releaseHash: null,
    phases: [],
  });
  const [lastRun, setLastRun] = useState<Run | null>(initial);
  const [pausedFor, setPausedFor] = useState<{
    readonly id: RunId;
    readonly revision: number;
    readonly authorizing: boolean;
  } | null>(null);
  const last = useRef<Run | null>(initial);
  const events = useRef<EventReceipt>({ cursor: 0, releaseHash: null, phases: [] });
  useEffect(() => {
    const controller = new AbortController();
    const deadline = Date.now() + 150_000;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function read(): Promise<void> {
      const result = await request(runPath(id, "state"), runSchema, { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (result.ok) {
        if (
          result.value.run_id !== id ||
          result.value.state.version < (last.current?.state.version ?? 0)
        ) {
          setRemote({ kind: "error", error: new RequestFault("stale-or-mismatched-run") });
          return;
        }
        last.current = result.value;
        setLastRun(result.value);
        setRemote({ kind: "ready", value: result.value });
      } else setRemote({ kind: "error", error: result.error });
      try {
        const text = await http(
          `${runPath(id, "events")}?follow=false&after=${events.current.cursor}`,
          { signal: controller.signal },
        ).text();
        if (controller.signal.aborted) return;
        events.current = readEvents(text, id, events.current);
        setReceipt(events.current);
        setEventFault(null);
      } catch (error) {
        const failure = requestFault(error);
        if (controller.signal.aborted) return;
        setEventFault(failure.code);
      }
      if (controller.signal.aborted) return;
      const monitoring = !result.ok || result.value.state.status === "active" || authorizing;
      if (monitoring && Date.now() < deadline)
        timer = setTimeout(() => {
          void read();
        }, 1500);
      else if (monitoring) setPausedFor({ id, revision, authorizing });
    }
    void read();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [id, revision, authorizing]);
  const paused =
    pausedFor !== null &&
    pausedFor.id === id &&
    pausedFor.revision === revision &&
    pausedFor.authorizing === authorizing;
  return {
    remote,
    last: lastRun,
    receipt,
    eventFault,
    paused,
    refresh: () => setRevision((value) => value + 1),
  };
}
