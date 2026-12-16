"use client";

import { useEffect, useState } from "react";
import type { z } from "zod";
import type { Remote } from "./contracts";
import { request } from "./http";

export function useResource<T>(path: string, schema: z.ZodType<T>) {
  const [generation, setGeneration] = useState(0);
  const [record, setRecord] = useState<{
    readonly path: string;
    readonly generation: number;
    readonly remote: Remote<T>;
  }>({ path, generation, remote: { kind: "pending" } });
  useEffect(() => {
    const controller = new AbortController();
    async function read(): Promise<void> {
      const result = await request(path, schema, { signal: controller.signal });
      if (controller.signal.aborted) return;
      setRecord({
        path,
        generation,
        remote: result.ok
          ? { kind: "ready", value: result.value }
          : { kind: "error", error: result.error },
      });
    }
    void read();
    return () => controller.abort();
  }, [path, schema, generation]);
  function refresh(): void {
    setGeneration((current) => current + 1);
  }
  const remote: Remote<T> =
    record.path === path && record.generation === generation ? record.remote : { kind: "pending" };
  return { remote, refresh };
}
