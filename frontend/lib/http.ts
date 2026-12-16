import ky, { HTTPError, NetworkError, TimeoutError } from "ky";
import { z } from "zod";
import { RequestFault } from "./contracts";

export const http = ky.create({
  retry: 0,
  timeout: 15_000,
  totalTimeout: 20_000,
  cache: "no-store",
  maxResponseSize: 32 * 1024 * 1024,
});
const faultSchema = z.object({ detail: z.object({ code: z.string() }) });
export type ReadResult<T> =
  | { readonly ok: true; readonly value: T }
  | { readonly ok: false; readonly error: RequestFault };
type RequestOptions = {
  readonly signal: AbortSignal;
  readonly method?: "POST";
  readonly json?: unknown;
  readonly timeout?: number;
};

export function requestFault(error: unknown): RequestFault {
  if (error instanceof RequestFault) return error;
  if (error instanceof HTTPError) {
    const parsed = faultSchema.safeParse(error.data);
    return new RequestFault(
      parsed.success ? parsed.data.detail.code : `request-refused-${error.response.status}`,
      error.response.status,
    );
  }
  if (error instanceof TimeoutError) return new RequestFault("request-deadline-exceeded");
  if (error instanceof DOMException && error.name === "TimeoutError")
    return new RequestFault("request-deadline-exceeded");
  if (error instanceof NetworkError) return new RequestFault("backend-unreachable");
  if (error instanceof DOMException && error.name === "AbortError")
    return new RequestFault("request-interrupted");
  if (error instanceof SyntaxError) return new RequestFault("invalid-api-json");
  throw error;
}

export async function request<T>(
  path: string,
  schema: z.ZodType<T>,
  options: RequestOptions,
): Promise<ReadResult<T>> {
  try {
    const body: unknown = await http(path, {
      ...options,
      totalTimeout: options.timeout ?? 20_000,
    }).json();
    const parsed = schema.safeParse(body);
    return parsed.success
      ? { ok: true, value: parsed.data }
      : { ok: false, error: new RequestFault("api-contract-mismatch") };
  } catch (error) {
    return { ok: false, error: requestFault(error) };
  }
}
