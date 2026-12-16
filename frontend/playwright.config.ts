import { defineConfig } from "@playwright/test";
import { createServer } from "node:net";
import { randomUUID } from "node:crypto";
import { resolve } from "node:path";

const supplied = process.env["TASK20_UI_URL"];
let port = Number(process.env["TASK20_E2E_PORT"] ?? 0);
if (port === 0 && supplied === undefined) {
  const listener = createServer();
  await new Promise<void>((done) => listener.listen(0, "127.0.0.1", done));
  const address = listener.address();
  if (address === null || typeof address === "string")
    throw new TypeError("Expected owned TCP port");
  port = address.port;
  process.env["TASK20_E2E_PORT"] = String(port);
  await new Promise<void>((done, reject) =>
    listener.close((error) => (error ? reject(error) : done())),
  );
}
let apiPort = Number(process.env["TASK20_API_PORT"] ?? 0);
if (apiPort === 0 && supplied === undefined) {
  const listener = createServer();
  await new Promise<void>((done) => listener.listen(0, "127.0.0.1", done));
  const address = listener.address();
  if (address === null || typeof address === "string")
    throw new TypeError("Expected owned API port");
  apiPort = address.port;
  process.env["TASK20_API_PORT"] = String(apiPort);
  await new Promise<void>((done, reject) =>
    listener.close((error) => (error ? reject(error) : done())),
  );
}
const runtime =
  process.env["TASK20_RUNTIME"] ?? resolve("../.omo/evidence/task-20", `runtime-${randomUUID()}`);
process.env["TASK20_RUNTIME"] = runtime;

export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 90_000,
  expect: { timeout: 12_000 },
  reporter: [["list"]],
  use: {
    baseURL: supplied ?? `http://127.0.0.1:${port}`,
    browserName: "chromium",
    channel: "msedge",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  ...(supplied
    ? {}
    : {
        webServer: [
          {
            command: `uv run --project .. python -B ../.omo/evidence/task-20/serve.py "${runtime}" ${apiPort}`,
            url: `http://127.0.0.1:${apiPort}/api/replays`,
            reuseExistingServer: false,
            timeout: 60_000,
            stdout: "pipe",
            env: {
              UV_OFFLINE: "1",
              UV_NO_SYNC: "1",
              PYTHONDONTWRITEBYTECODE: "1",
              OTEL_SDK_DISABLED: "true",
              LANGCHAIN_TRACING_V2: "false",
            },
          },
          {
            command: `npm run dev -- --port ${port}`,
            url: `http://127.0.0.1:${port}`,
            reuseExistingServer: false,
            timeout: 60_000,
            gracefulShutdown: { signal: "SIGTERM", timeout: 5000 },
            env: {
              NEXT_TELEMETRY_DISABLED: "1",
              NEXT_PUBLIC_DISABLE_REACT_DEVTOOLS: "1",
              GENESIS_MED_API_URL: `http://127.0.0.1:${apiPort}`,
              GENESIS_MED_SOURCE_LABEL:
                "Task 20 NONPRODUCTION components; constructed replication probe",
            },
          },
        ],
      }),
});
