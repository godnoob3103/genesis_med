import { expect, test } from "@playwright/test";
import { resolve as evidencePath } from "node:path";

test("research consent and a nonblank question are required before creation", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  const writes: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST") writes.push(request.url());
  });
  await page.goto("/");
  const review = page.getByRole("button", { name: "Review frozen plan" });
  await expect(review).toBeDisabled();
  await page.getByRole("textbox", { name: "Research question", exact: true }).fill("   ");
  await page.getByLabel("I understand this uses synthetic data only").check();
  await expect(review).toBeDisabled();
  await expect(page.getByRole("button", { name: "Authorize calculation" })).toHaveCount(0);
  expect(writes).toEqual([]);
  await page.screenshot({
    path: evidencePath(
      process.env["TASK20_EVIDENCE"] ?? "../.omo/evidence/task-20",
      "research-1440-light.png",
    ),
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByLabel("Appearance", { exact: true }).selectOption("dark");
  await expect(review).toBeDisabled();
  await page.screenshot({
    path: evidencePath(
      process.env["TASK20_EVIDENCE"] ?? "../.omo/evidence/task-20",
      "research-390-dark.png",
    ),
    fullPage: true,
  });
});

test("a failed replay read remains unknown and offers retry", async ({ page }) => {
  await page.route("**/api/replays", (route) =>
    route.fulfill({ status: 503, json: { detail: { code: "evidence-unavailable" } } }),
  );
  await page.goto("/");
  await page.getByRole("button", { name: "REPLAY", exact: true }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("evidence-unavailable");
  await expect(page.getByRole("button", { name: "Retry replay catalogue" })).toBeVisible();
  await expect(page.getByText("No released runs yet.", { exact: true })).toHaveCount(0);
});

test("held creation is single submission and a refusal stays failure", async ({ page }) => {
  let release: (() => void) | undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let requests = 0;
  await page.route("**/api/runs", async (route) => {
    requests += 1;
    await gate;
    await route.fulfill({ status: 503, json: { detail: { code: "development-slots-exhausted" } } });
  });
  await page.goto("/");
  await page
    .getByRole("textbox", { name: "Research question", exact: true })
    .fill("Compare synthetic asthma discovery groups");
  await page.getByLabel("I understand this uses synthetic data only").check();
  await page.getByRole("button", { name: "Review frozen plan" }).click();
  await expect(page.getByRole("button", { name: "Reviewing request" })).toBeDisabled();
  release?.();
  await expect(page.getByRole("main").getByRole("alert")).toContainText(
    "development-slots-exhausted",
  );
  await expect(page.getByRole("button", { name: "Review frozen plan" })).toBeEnabled();
  expect(requests).toBe(1);
});
