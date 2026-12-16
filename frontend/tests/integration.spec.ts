import { expect, test } from "@playwright/test";
import { createHash } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { evidenceSchema, resultsSchema, runPath, runSchema } from "../lib/contracts";
import { statisticsSchema } from "../lib/science";
import { authorize, review } from "./flow";

test("human authorization publishes computed values and a source-bound ZIP; replay performs no writes", async ({
  page,
  request,
}) => {
  const writes: string[] = [];
  page.on("request", (entry) => {
    if (entry.method() === "POST") writes.push(entry.url());
  });
  const run = await review(page, { cohort_id: "dev-01", arm: "C" });
  const before = runSchema.parse(await (await request.get(runPath(run.run_id, "state"))).json());
  expect(before.state.status).toBe("waiting");
  expect(before.completed_phases).toEqual([]);
  expect((await request.get(runPath(run.run_id, "results"))).status()).toBe(409);
  const stale = await request.post(runPath(run.run_id, "authorize"), {
    data: { expected_version: before.state.version + 1 },
  });
  expect(stale.status()).toBe(409);
  expect(await authorize(page)).toBe(200);
  await expect(page.getByText("Execution completed", { exact: true })).toBeVisible({
    timeout: 20_000,
  });
  await expect(page.getByRole("button", { name: "Download reproducibility ZIP" })).toBeEnabled();
  const results = resultsSchema.parse(
    await (await request.get(runPath(run.run_id, "results"))).json(),
  );
  const evidence = evidenceSchema.parse(
    await (await request.get(runPath(run.run_id, "evidence"))).json(),
  );
  const index = results.tools.findIndex((tool) => tool.tool_name === "statistics");
  const payload = results.outputs[index]?.values.find((entry) => entry.field === "payload")?.value;
  if (typeof payload !== "string") throw new TypeError("Actual statistics payload required");
  const statistics = statisticsSchema.parse(JSON.parse(payload));
  const gene = statistics.genes[0];
  if (gene === undefined || results.release === null)
    throw new TypeError("Computed gene and persisted release required");
  await page.getByLabel("Inspect discovery gene").selectOption(gene.gene_id);
  const values = page.getByRole("definition").filter({ hasText: String(gene.beta) });
  await expect(values).toHaveCount(1);
  const registry = results.state.registry;
  if (registry === null) throw new TypeError("Frozen registry required");
  expect(registry.candidates.length).toBeLessThanOrEqual(10);
  const rows = page
    .getByRole("region", { name: "Candidate scores and replication" })
    .locator("tbody tr");
  await expect(rows).toHaveCount(registry.candidates.length);
  for (const candidate of registry.candidates) {
    const row = rows.filter({
      has: page.getByRole("rowheader", { name: new RegExp(`^${candidate.gene_id}`) }),
    });
    await expect(row).toContainText(
      [candidate.s, candidate.e, candidate.b, candidate.r, candidate.p].map(String).join(" / "),
    );
    await expect(row).toContainText(`[${candidate.ci_low}, ${candidate.ci_high}]`);
  }
  await page.getByRole("button", { name: "Evidence: computed-statistic", exact: true }).click();
  await expect(page.getByTestId("evidence-node-detail")).toContainText(
    evidence.evidence[0]?.evidence_sha256 ?? "missing evidence hash",
  );
  const selectedConnections = evidence.edges.filter(
    (edge) =>
      (edge.kind === "grounds" && edge.from === "computed-statistic") ||
      (edge.kind === "produced" && edge.to === "computed-statistic"),
  );
  await expect(
    page.getByRole("region", { name: "Evidence graph", exact: true }).locator(".graph-edges li"),
  ).toHaveCount(
    new Set(selectedConnections.map((edge) => JSON.stringify([edge.kind, edge.from, edge.to])))
      .size,
  );
  await expect(page.getByTestId("release-hash")).toHaveText(
    results.release.decision.release_sha256,
  );
  const downloaded = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download reproducibility ZIP" }).click();
  const download = await downloaded;
  const archive = resolve(
    process.env["TASK20_RUNTIME"] ?? "../.omo/evidence/task-20",
    "browser-download.zip",
  );
  await download.saveAs(archive);
  const hash = createHash("sha256")
    .update(await readFile(archive))
    .digest("hex");
  await expect(page.getByTestId("download-hash")).toHaveText(hash);
  await writeFile(
    resolve(archive, "..", "browser-result.json"),
    JSON.stringify({ run, results, evidence, archive_sha256: hash }, null, 2),
  );
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.screenshot({
    path: resolve(
      process.env["TASK20_EVIDENCE"] ?? "../.omo/evidence/task-20",
      "computed-1440-light.png",
    ),
    fullPage: true,
  });
  const totalWrites = writes.length;
  await page.getByRole("button", { name: "REPLAY", exact: true }).click();
  await page.getByRole("button", { name: "Open recorded evidence" }).click();
  await expect(
    page.getByText("Recorded evidence. No new run, authorization or computation."),
  ).toBeVisible();
  await expect(page.getByTestId("release-hash")).toHaveText(
    results.release.decision.release_sha256,
  );
  await expect(page.getByRole("button", { name: "Authorize calculation" })).toHaveCount(0);
  expect(writes.length).toBe(totalWrites);
  const after = runSchema.parse(await (await request.get(runPath(run.run_id, "state"))).json());
  expect(after.state).toEqual(results.state);
});

for (const scenario of [
  { cohort_id: "dev-02", arm: "C", reason: "no_candidates", label: "No candidates" },
  {
    cohort_id: "dev-03",
    arm: "C",
    reason: "no_measurable_genes",
    label: "Replication inconclusive",
  },
  { cohort_id: "dev-01", arm: "B", reason: "replication_failure", label: "Replication fail" },
] as const) {
  test(`${scenario.label} remains separate from completed execution`, async ({ page }) => {
    await review(page, scenario);
    expect(await authorize(page)).toBe(200);
    await expect(page.getByText("Execution completed", { exact: true })).toBeVisible();
    await expect(page.getByTestId("scientific-reason")).toHaveText(scenario.reason);
    await expect(page.getByText(scenario.label, { exact: true })).toBeVisible();
  });
}

for (const scenario of [
  {
    cohort_id: "dev-01",
    arm: "D",
    label: "Execution halted",
    reason: "human-review:component-sensitivity",
  },
  {
    cohort_id: "dev-01",
    arm: "A",
    label: "Execution failed",
    reason: "component-controlled-failure",
  },
  {
    cohort_id: "dev-02",
    arm: "A",
    label: "Execution rejected",
    reason: "component-controlled-rejected",
  },
  {
    cohort_id: "dev-02",
    arm: "B",
    label: "Execution cancelled by the service",
    reason: "component-controlled-cancelled",
  },
] as const) {
  test(`${scenario.label} exposes the durable cause without a successful publication`, async ({
    page,
  }) => {
    await review(page, scenario);
    expect(await authorize(page)).toBe(409);
    await expect(page.getByText(scenario.label, { exact: true })).toBeVisible();
    await expect(page.getByText(`Reason: ${scenario.reason}`, { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Download reproducibility ZIP" })).toHaveCount(0);
    if (scenario.arm === "D")
      await expect(page.getByRole("heading", { name: "NEMESIS and Tag a Human" })).toBeVisible();
  });
}

test("malformed input and unavailable allocations fail before any plan is offered", async ({
  page,
  request,
}) => {
  expect(
    (
      await request.post("/api/runs", {
        headers: { origin: "https://unrelated.example" },
        data: {},
      })
    ).status(),
  ).toBe(403);
  expect(
    (
      await request.post("/api/runs", {
        data: { question: "   ", cohort_id: "dev-01", arm: "C", provider_mode: "scripted" },
      })
    ).status(),
  ).toBe(422);
  await page.goto("/");
  await page
    .getByRole("textbox", { name: "Research question", exact: true })
    .fill("Unavailable component allocation");
  await page.getByLabel("Approved synthetic cohort").selectOption("dev-03");
  await page.getByLabel("Research arm", { exact: true }).selectOption("A");
  await page.getByLabel("I understand this uses synthetic data only").check();
  await page.getByRole("button", { name: "Review frozen plan" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText(
    "component-allocation-unavailable",
  );
  await expect(page.getByRole("button", { name: "Authorize calculation" })).toHaveCount(0);
});
