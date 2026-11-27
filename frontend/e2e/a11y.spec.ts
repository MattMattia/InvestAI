import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

// WCAG 2.1 A/AA audit with axe-core. Only serious and critical violations fail the test;
// the full report is attached to the Playwright HTML report for review.
const BLOCKING_IMPACTS = new Set(["serious", "critical"]);

test("home page has no serious accessibility violations", async ({ page }, testInfo) => {
  await page.goto("/");
  await expect(page.locator("#root > *").first()).toBeVisible();

  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();

  await testInfo.attach("axe-results.json", {
    body: JSON.stringify(results.violations, null, 2),
    contentType: "application/json",
  });

  const blocking = results.violations.filter((v) => BLOCKING_IMPACTS.has(v.impact ?? ""));
  const summary = blocking.map((v) => `${v.id} (${v.impact}): ${v.nodes.length} nodes - ${v.help}`);
  expect(blocking, summary.join("\n")).toEqual([]);
});
