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

function buildLiveQuotesPayload(overrides: Record<string, unknown>) {
  return {
    success: true,
    data: {
      quotes: [
        {
          ticker: "GGAL",
          name: "Grupo Financiero Galicia",
          asset_type: "STOCK",
          currency: "ARS",
          last_price: 5000,
          change_pct: 1.5,
          change_nominal: 75,
          high_price: 5100,
          low_price: 4900,
          volume_shares: 1000,
          updated_at: "2026-01-02T15:00:00Z",
          data_freshness: "LIVE",
          last_real_update_at: "2026-01-02T15:00:00Z",
        },
        {
          ticker: "YPFD",
          name: "YPF S.A.",
          asset_type: "STOCK",
          currency: "ARS",
          last_price: 29850,
          change_pct: -0.8,
          change_nominal: -240,
          high_price: 30200,
          low_price: 29700,
          volume_shares: 500,
          updated_at: "2026-01-02T15:00:00Z",
          data_freshness: "LIVE",
          last_real_update_at: "2026-01-02T15:00:00Z",
        },
      ],
      ccl_rate: 1600,
      mep_rate: 1550,
      data_source: "YAHOO_LIVE",
      updated_at: "2026-01-02T15:00:00Z",
      is_market_open: true,
      sessions: {
        BYMA_EQUITY: { state: "CORE", is_trading_active: true },
        BYMA_FIXED_INCOME: { state: "CORE", is_trading_active: true },
        US_EQUITIES_23X5: { state: "CORE", is_trading_active: true },
      },
      stale_after_seconds: 300,
      delayed_after_seconds: 60,
      ...overrides,
    },
    meta: { request_id: "e2e-freshness-override" },
  };
}

test("market monitor LIVE state shows live badge and no warning banner", async ({
  page,
}, testInfo) => {
  await signIn(page);
  await page.goto("/#market");
  await expect(page.getByText("COTIZACIONES EN VIVO (AUTO-SYNC 5s)")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByText(/Datos (desactualizados|demorados)/)).toHaveCount(0);
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor DELAYED state hides en vivo and passes a11y", async ({ page }, testInfo) => {
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        data_freshness: "DELAYED",
        last_real_update_at: "2026-01-02T14:58:00Z",
        age_seconds: 120,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-01-02T15:00:00Z",
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  await expect(page.getByText("COTIZACIONES DEMORADAS (AUTO-SYNC 5s)")).toBeVisible();
  await expect(page.getByText(/COTIZACIONES EN VIVO/i)).toHaveCount(0);
  const statusBanner = page.getByRole("status").filter({ hasText: "Datos demorados" });
  await expect(statusBanner).toBeVisible();
  await expect(statusBanner).toContainText("hace 2 min");
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor STALE and FX STALE banner passes a11y", async ({ page }, testInfo) => {
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        data_freshness: "STALE",
        last_real_update_at: "2026-01-02T14:48:00Z",
        age_seconds: 720,
        fx_data_freshness: "STALE",
        fx_last_real_update_at: new Date(Date.now() - 15 * 60 * 1000).toISOString(),
        quotes: [
          {
            ticker: "GGAL",
            name: "Grupo Financiero Galicia",
            asset_type: "STOCK",
            currency: "ARS",
            last_price: 5000,
            change_pct: 1.5,
            change_nominal: 75,
            high_price: 5100,
            low_price: 4900,
            volume_shares: 1000,
            updated_at: "2026-01-02T14:48:00Z",
            data_freshness: "STALE",
            last_real_update_at: "2026-01-02T14:48:00Z",
          },
          {
            ticker: "YPFD",
            name: "YPF S.A.",
            asset_type: "STOCK",
            currency: "ARS",
            last_price: 29850,
            change_pct: -0.8,
            change_nominal: -240,
            high_price: 30200,
            low_price: 29700,
            volume_shares: 500,
            updated_at: "2026-01-02T15:00:00Z",
            data_freshness: "LIVE",
            last_real_update_at: "2026-01-02T15:00:00Z",
          },
        ],
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  await expect(page.getByText("FUENTE NO DISPONIBLE")).toBeVisible();
  await expect(page.getByText(/COTIZACIONES EN VIVO/i)).toHaveCount(0);
  const alertBanner = page.getByRole("alert");
  await expect(alertBanner).toBeVisible();
  await expect(alertBanner).toContainText(
    "Fuente de cotizaciones caída o sin respuesta: última cotización real hace 12 min.",
  );
  await expect(alertBanner).toContainText("Tipo de cambio CCL/MEP desactualizado");
  await expect(page.getByText("Desactualizado", { exact: true })).toBeVisible();
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor STALE with null timestamp renders fallback copy", async ({
  page,
}, testInfo) => {
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        data_freshness: "STALE",
        last_real_update_at: null,
        age_seconds: null,
        fx_data_freshness: "STALE",
        fx_last_real_update_at: null,
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  const alertBanner = page.getByRole("alert");
  await expect(alertBanner).toBeVisible();
  await expect(alertBanner).toContainText(
    "Fuente de cotizaciones caída o sin respuesta: sin cotizaciones reales desde el inicio.",
  );
  await expect(alertBanner).toContainText(
    "Tipo de cambio CCL/MEP desactualizado: sin cotizaciones FX reales desde el inicio.",
  );
  await expectNoBlockingViolations(page, testInfo);
});

test("portfolio MTM valuation view surfaces STALE banner via /market/freshness", async ({
  page,
}, testInfo) => {
  await page.route("**/api/v1/market/freshness**", (route) =>
    route.fulfill({
      json: {
        success: true,
        data: {
          data_freshness: "STALE",
          last_real_update_at: "2026-01-02T14:40:00Z",
          stale_after_seconds: 300,
          delayed_after_seconds: 60,
          age_seconds: 1200,
          fx_data_freshness: "STALE",
          fx_last_real_update_at: "2026-01-02T14:40:00Z",
        },
        meta: { request_id: "e2e-mtm-stale" },
      },
    }),
  );

  await signIn(page);
  await page.goto("/#portfolios?id=p-1");

  const alertBanner = page.getByRole("alert");
  await expect(alertBanner).toBeVisible();
  await expect(alertBanner).toContainText(
    "Datos desactualizados: última cotización real hace 20 min.",
  );
  await expect(page.getByText(/Precios MTM desactualizados/)).toBeVisible();
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor STALE banner wraps without horizontal clipping on mobile", async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        data_freshness: "STALE",
        last_real_update_at: "2026-01-02T14:48:00Z",
        age_seconds: 720,
        fx_data_freshness: "STALE",
        fx_last_real_update_at: new Date(Date.now() - 10 * 60 * 1000).toISOString(),
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  const alertBanner = page.getByRole("alert");
  await expect(alertBanner).toBeVisible();
  const layoutMetrics = await alertBanner.evaluate((el) => ({
    noBannerOverflow: el.scrollWidth <= el.clientWidth + 1,
    bannerWidth: el.getBoundingClientRect().width,
    noDocOverflow: document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1,
  }));
  expect(layoutMetrics.noBannerOverflow).toBe(true);
  expect(layoutMetrics.bannerWidth).toBeGreaterThanOrEqual(300);
  expect(layoutMetrics.noDocOverflow).toBe(true);
  await expectNoBlockingViolations(page, testInfo);
});

test("portfolio FX_UNAVAILABLE and PARTIAL_STALE banners pass a11y", async ({ page }, testInfo) => {
  await page.route("**/api/v1/portfolios/p-1", (route) =>
    route.fulfill({
      json: {
        id: "p-1",
        user_id: "u-1",
        name: "Cartera Mixta E2E",
        investor_profile: "MODERATE",
        cash_balance_ars: 100000,
        cash_balance_usd: 200,
        total_market_value_ars: null,
        total_market_value_usd: null,
        total_cost_ars: null,
        unrealized_pnl_ars: null,
        unrealized_pnl_pct: null,
        subtotal_ars: "165000.00",
        subtotal_usd: "884.50",
        fx_ccl_used: null,
        fx_data_freshness: "STALE",
        stale_tickers: ["AL30D"],
        warnings: [],
        valuation_status: "FX_UNAVAILABLE",
        holdings_count: 1,
        holdings: [
          {
            id: 2,
            portfolio_id: "p-1",
            asset_ticker: "AL30D",
            quantity: "1000",
            average_buy_price: "65.00",
            current_price: "68.45",
            price_unit: 100,
            price_freshness: "STALE",
            price_is_real: false,
            market_value_native: "684.50",
            total_cost_native: "650.00",
            unrealized_pnl_native: "34.50",
            unrealized_pnl_pct: "5.31",
            weight_pct: null,
            scale_warning: null,
            asset: {
              ticker: "AL30D",
              name: "Bono AL30D",
              asset_type: "BOND_SOVEREIGN",
              currency: "USD",
              sector: "GOVERNMENT",
              market: "BYMA",
              price_unit: 100,
            },
          },
        ],
      },
    }),
  );

  await signIn(page);
  await page.goto("/#portfolios?id=p-1");

  await expect(page.getByRole("alert")).toContainText(
    "Sin tipo de cambio CCL real disponible: los saldos en ARS y USD se informan por separado.",
  );
  await expect(page.getByRole("status")).toContainText(
    "Valuación parcial con precios de referencia (sin cotización real vigente: AL30D).",
  );
  await expect(page.getByLabel("Sin cotización real vigente")).toBeVisible();
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor closed state with CEDEAR overnight gap, no-feed overnight, and bond without source passes a11y", async ({
  page,
}, testInfo) => {
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        is_market_open: false,
        data_freshness: "DELAYED",
        last_real_update_at: "2026-12-26T21:25:00Z",
        age_seconds: 240,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-12-27T01:28:00Z",
        sessions: {
          BYMA_EQUITY: { state: "CLOSED", is_trading_active: false },
          BYMA_FIXED_INCOME: { state: "CLOSED", is_trading_active: false },
          US_EQUITIES_23X5: { state: "OVERNIGHT", is_trading_active: false },
        },
        quotes: [
          {
            ticker: "SPY",
            name: "SPDR S&P 500 ETF Trust (CEDEAR 60:1)",
            asset_type: "CEDEAR",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CLOSED",
            market_open: false,
            last_price: 21680,
            change_pct: 0.84,
            change_nominal: 180,
            high_price: 21750,
            low_price: 21450,
            volume_shares: 410400,
            updated_at: "2026-12-26T21:25:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "DELAYED",
            last_real_update_at: "2026-12-26T21:25:00Z",
            overnight_gap: {
              ticker: "SPY",
              ratio: 60,
              theoretical_price_ars: 21606.08,
              gap_nominal_ars: -73.92,
              gap_pct: -0.34,
              byma_close_ars: 21680,
              byma_close_at: "2026-12-26T21:00:00Z",
              us_price_usd: 740.23,
              us_price_at: "2026-12-27T00:55:00Z",
              us_price_session: "POST_MARKET",
              us_current_session: "OVERNIGHT",
              ccl_rate: 1751.3,
              ccl_observed_at: "2026-12-27T01:28:00Z",
              overnight_source_available: false,
              gap_reason: null,
              informational_only: true,
            },
          },
          {
            ticker: "GGAL",
            name: "Grupo Financiero Galicia",
            asset_type: "STOCK",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CLOSED",
            market_open: false,
            last_price: 5000,
            change_pct: 1.5,
            change_nominal: 75,
            high_price: 5100,
            low_price: 4900,
            volume_shares: 1000,
            updated_at: "2026-12-26T21:25:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "DELAYED",
            last_real_update_at: "2026-12-26T21:25:00Z",
          },
          {
            ticker: "AL30",
            name: "Bono República Argentina Step Up 2030 (ARS)",
            asset_type: "BOND",
            currency: "ARS",
            market_calendar: "BYMA_FIXED_INCOME",
            session_state: "CLOSED",
            market_open: false,
            last_price: 83870,
            change_pct: 0,
            change_nominal: 0,
            high_price: 83870,
            low_price: 83870,
            volume_shares: 0,
            updated_at: "2026-12-26T21:25:00Z",
            data_source: "CACHE_FALLBACK",
            data_freshness: "STALE",
            last_real_update_at: null,
          },
        ],
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  await expect(page.getByText("MERCADO CERRADO")).toBeVisible();
  await expect(page.getByText("ÚLTIMO CIERRE VERIFICADO")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page.getByText(/AFTER-HOURS/i)).toHaveCount(0);
  await expect(page.getByText("Demorado")).toHaveCount(0);
  await expect(page.getByText("-0.34%")).toBeVisible();
  await expect(page.getByText("Sin feed nocturno (20–04 ET)")).toBeVisible();
  await expect(page.getByText("Sin precio real")).toBeVisible();
  await expectNoBlockingViolations(page, testInfo);
});

test("market monitor closed state with STALE source hides CEDEAR gap and passes a11y", async ({
  page,
}, testInfo) => {
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: buildLiveQuotesPayload({
        is_market_open: false,
        data_freshness: "STALE",
        last_real_update_at: "2026-12-26T20:00:00Z",
        age_seconds: 1800,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-12-26T20:29:00Z",
        sessions: {
          BYMA_EQUITY: { state: "CLOSED", is_trading_active: false },
        },
        quotes: [
          {
            ticker: "SPY",
            name: "SPDR S&P 500 ETF Trust (CEDEAR 60:1)",
            asset_type: "CEDEAR",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CLOSED",
            market_open: false,
            last_price: 21680,
            change_pct: 0.84,
            change_nominal: 180,
            high_price: 21750,
            low_price: 21450,
            volume_shares: 410400,
            updated_at: "2026-12-26T20:00:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "STALE",
            last_real_update_at: "2026-12-26T20:00:00Z",
            overnight_gap: {
              ticker: "SPY",
              ratio: 60,
              theoretical_price_ars: 21606.08,
              gap_nominal_ars: -73.92,
              gap_pct: -0.34,
              byma_close_ars: 21680,
              byma_close_at: "2026-12-26T21:00:00Z",
              us_price_usd: 740.23,
              us_price_at: "2026-12-27T00:55:00Z",
              us_price_session: "POST_MARKET",
              us_current_session: "POST_MARKET",
              ccl_rate: 1751.3,
              ccl_observed_at: "2026-12-27T00:58:00Z",
              overnight_source_available: true,
              gap_reason: null,
              informational_only: true,
            },
          },
        ],
      }),
    }),
  );

  await signIn(page);
  await page.goto("/#market");

  await expect(page.getByText("FUENTE NO DISPONIBLE")).toBeVisible();
  await expect(page.getByRole("alert")).toContainText(
    "Fuente de cotizaciones caída o sin respuesta",
  );
  await expect(page.getByText("Sin datos vigentes")).toBeVisible();
  await expect(page.getByText("-0.34%")).toHaveCount(0);
  await expectNoBlockingViolations(page, testInfo);
});
