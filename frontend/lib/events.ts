import { releaseSchema, RequestFault, stateSchema } from "./contracts";
import type { RunId } from "./contracts";

export type EventReceipt = {
  readonly cursor: number;
  readonly releaseHash: string | null;
  readonly phases: readonly string[];
};

export function readEvents(text: string, id: RunId, previous: EventReceipt): EventReceipt {
  let cursor = previous.cursor;
  let releaseHash = previous.releaseHash;
  const observed = new Set(previous.phases);
  for (const block of text.replaceAll("\r\n", "\n").split("\n\n")) {
    const fields = block.split("\n");
    const event = fields.find((line) => line.startsWith("event: "))?.slice(7);
    if (event === undefined) continue;
    const data = fields
      .filter((line) => line.startsWith("data: "))
      .map((line) => line.slice(6))
      .join("\n");
    if (event === "error") throw new RequestFault("event-stream-interrupted");
    const eventId = Number(fields.find((line) => line.startsWith("id: "))?.slice(4));
    if (!Number.isSafeInteger(eventId) || eventId < 1)
      throw new RequestFault("invalid-event-cursor");
    if (eventId <= cursor) continue;
    const body: unknown = JSON.parse(data);
    switch (event) {
      case "state": {
        const parsed = stateSchema.safeParse(body);
        if (!parsed.success || parsed.data.run_id !== id || parsed.data.version !== eventId)
          throw new RequestFault("event-state-mismatch");
        observed.add(`${parsed.data.phase} · ${parsed.data.status}`);
        break;
      }
      case "release": {
        const parsed = releaseSchema.safeParse(body);
        if (!parsed.success || parsed.data.decision.run_id !== id)
          throw new RequestFault("event-release-mismatch");
        releaseHash = parsed.data.decision.release_sha256;
        break;
      }
      default:
        throw new RequestFault("unrecognized-event");
    }
    cursor = eventId;
  }
  return { cursor, releaseHash, phases: [...observed] };
}
