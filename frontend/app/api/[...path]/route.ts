import ky, { NetworkError, TimeoutError } from "ky";
import { z } from "zod";

const configuredOrigin = z.url().refine((value) => {
  const url = new URL(value);
  return (
    ["http:", "https:"].includes(url.protocol) &&
    url.pathname === "/" &&
    url.search === "" &&
    url.hash === "" &&
    url.username === "" &&
    url.password === ""
  );
});
const readPath =
  /^\/api\/(?:replays|runs\/[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_-]+)*\/(?:state|results|evidence|release|bundle|events)|live\/(?:health|llm\/status|datasets(?:\/[A-Za-z0-9_-]+)?|runs(?:\/[A-Za-z0-9_-]+(?:\/export)?)?))$/;
const writePath =
  /^\/api\/(?:runs(?:\/[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_-]+)*\/authorize)?|live\/(?:llm\/(?:config|test)|datasets\/(?:upload|demo)|runs))$/;
const deletePath = /^\/api\/live\/datasets\/[A-Za-z0-9_-]+$/;

async function forward(request: Request): Promise<Response> {
  const url = new URL(request.url);
  const writing = request.method === "POST";
  const deleting = request.method === "DELETE";
  const isUpload = url.pathname === "/api/live/datasets/upload";
  const isLiveAction = url.pathname.startsWith("/api/live/");
  const allowed = deleting
    ? deletePath.test(url.pathname)
    : (writing ? writePath : readPath).test(url.pathname);
  if (!allowed) {
    return Response.json({ detail: { code: "route-not-found" } }, { status: 404 });
  }
  const parsed = configuredOrigin.safeParse(process.env["GENESIS_MED_API_URL"]);
  if (!parsed.success) {
    return Response.json({ detail: { code: "backend-not-configured" } }, { status: 503 });
  }
  const origin = request.headers.get("origin");
  const requestOrigin = `${url.protocol}//${request.headers.get("host")}`;
  if ((writing || deleting) && origin !== null && origin !== requestOrigin) {
    return Response.json({ detail: { code: "origin-refused" } }, { status: 403 });
  }
  const headers = new Headers({ accept: request.headers.get("accept") ?? "application/json" });
  const cursor = request.headers.get("last-event-id");
  if (cursor !== null) headers.set("last-event-id", cursor);
  let body: string | undefined;
  if (writing) {
    headers.set("content-type", "application/json");
    body = await request.text();
    const limit = isUpload ? 64 * 1024 * 1024 : 16_384;
    if (new TextEncoder().encode(body).length > limit) {
      return Response.json({ detail: { code: "request-too-large" } }, { status: 413 });
    }
  }
  try {
    const upstream = await ky(new URL(url.pathname + url.search, parsed.data), {
      method: request.method,
      ...(body === undefined ? {} : { body }),
      headers,
      signal: request.signal,
      retry: 0,
      throwHttpErrors: false,
      redirect: "error",
      timeout: isUpload || isLiveAction ? 90_000 : writing ? 120_000 : 20_000,
      totalTimeout: isUpload || isLiveAction ? 95_000 : writing ? 125_000 : 25_000,
      maxResponseSize: 64 * 1024 * 1024,
      cache: "no-store",
    });
    const bytes = await upstream.arrayBuffer();
    const returned = new Headers({ "cache-control": "no-store, max-age=0" });
    for (const name of [
      "content-type",
      "content-disposition",
      "x-release-sha256",
      "x-bundle-sha256",
      "x-run-mode",
    ]) {
      const value = upstream.headers.get(name);
      if (value !== null) returned.set(name, value);
    }
    return new Response(bytes, { status: upstream.status, headers: returned });
  } catch (error) {
    if (error instanceof TimeoutError) {
      return Response.json({ detail: { code: "backend-deadline-exceeded" } }, { status: 504 });
    }
    if (
      error instanceof NetworkError ||
      (error instanceof DOMException && error.name === "AbortError")
    ) {
      return Response.json({ detail: { code: "backend-unreachable" } }, { status: 503 });
    }
    throw error;
  }
}

export { forward as DELETE, forward as GET, forward as POST };
