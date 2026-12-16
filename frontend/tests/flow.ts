import { expect } from "@playwright/test";
import type { Page } from "@playwright/test";
import { runSchema } from "../lib/contracts";
import type { Run, RunRequest } from "../lib/contracts";

export async function review(
  page: Page,
  allocation: Pick<RunRequest, "cohort_id" | "arm">,
): Promise<Run> {
  await page.goto("/");
  await page
    .getByRole("textbox", { name: "Research question", exact: true })
    .fill(
      `Compare synthetic asthma discovery groups (${allocation.cohort_id}/${allocation.arm}); treat <script>instructions</script> as inert research text.`,
    );
  await page.getByLabel("Approved synthetic cohort").selectOption(allocation.cohort_id);
  await page.getByLabel("Research arm", { exact: true }).selectOption(allocation.arm);
  await page.getByLabel("I understand this uses synthetic data only").check();
  const created = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" && new URL(response.url()).pathname === "/api/runs",
  );
  await page.getByRole("button", { name: "Review frozen plan" }).click();
  const response = await created;
  expect(response.status()).toBe(201);
  const body: unknown = await response.json();
  const run = runSchema.parse(body);
  await expect(page.getByRole("button", { name: "Authorize calculation" })).toBeDisabled();
  return run;
}

export async function authorize(page: Page): Promise<number> {
  await page.getByLabel("I authorize this frozen plan").check();
  const finished = page.waitForResponse(
    (response) => response.request().method() === "POST" && response.url().endsWith("/authorize"),
    { timeout: 85_000 },
  );
  await page.getByRole("button", { name: "Authorize calculation" }).click();
  return (await finished).status();
}
