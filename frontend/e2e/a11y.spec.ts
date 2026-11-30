import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, type TestInfo, test } from "@playwright/test";
import { mockApi, signIn } from "./support/mockApi";

// WCAG 2.1 A/AA audit with axe-core. Serious and critical violations fail the test, as do
// naming and ARIA rules at any impact; the full report is attached to the HTML report.
const BLOCKING_IMPACTS = new Set(["serious", "critical"]);
const BLOCKING_RULES = /^(label|select-name|nested-interactive|aria-)/;

interface View {
  name: string;
  hash: string;
  // Resolves once the view shows its own data, i.e. the app finished loading.
  ready: (page: Page) => Promise<void>;
}

const VIEWS: View[] = [
  {
    name: "portfolios",
    hash: "",
    ready: (page) => expect(page.getByRole("main").getByText("Cartera E2E")).toBeVisible(),
  },
  {
    name: "market",
    hash: "#market",
    ready: (page) =>
      expect(page.getByRole("cell", { name: "Grupo Financiero Galicia" })).toBeVisible(),
  },
  {
    name: "ingestion",
    hash: "#ingestion",
    ready: (page) => expect(page.getByLabel("Seleccionar portafolio:")).toHaveValue("p-1"),
  },
  {
    name: "metrics",
    hash: "#metrics",
    ready: (page) => expect(page.getByRole("cell", { name: /scheduler_runs_total/ })).toBeVisible(),
  },
];

async function expectNoBlockingViolations(page: Page, testInfo: TestInfo): Promise<void> {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();

  await testInfo.attach("axe-results.json", {
    body: JSON.stringify(results.violations, null, 2),
    contentType: "application/json",
  });

  const blocking = results.violations.filter(
    (v) => BLOCKING_IMPACTS.has(v.impact ?? "") || BLOCKING_RULES.test(v.id),
  );
  const summary = blocking.map(
    (v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`,
  );
  expect(summary).toEqual([]);
}

test.beforeEach(async ({ page }) => {
  await mockApi(page);
});

test("anonymous home has no serious accessibility violations", async ({ page }, testInfo) => {
  await page.goto("/");
  await expect(page.getByText("Sesión Anónima Activa")).toBeVisible();
  await expectNoBlockingViolations(page, testInfo);
});

for (const view of VIEWS) {
  test(`${view.name} view has no serious accessibility violations`, async ({ page }, testInfo) => {
    await signIn(page);
    await page.goto(`/${view.hash}`);
    await view.ready(page);
    await expectNoBlockingViolations(page, testInfo);
  });
}

test("a quote can be selected with the keyboard", async ({ page }) => {
  await signIn(page);
  await page.goto("/#market");

  const ticker = page.getByRole("button", { name: "YPFD", exact: true });
  await ticker.focus();
  await page.keyboard.press("Enter");

  await expect(page).toHaveURL(/ticker=YPFD/);
  await expect(ticker).toHaveAttribute("aria-current", "true");
});

test("the metrics filter and the portfolio filters have accessible names", async ({ page }) => {
  await signIn(page);
  await page.goto("/#metrics");
  await expect(page.getByRole("textbox", { name: "Filtrar series de métricas" })).toBeVisible();

  await page.goto("/");
  await expect(page.getByRole("textbox", { name: "Buscar cartera por nombre" })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Filtrar por perfil" })).toBeVisible();
});
