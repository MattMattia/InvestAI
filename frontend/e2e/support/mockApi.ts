import type { Page } from "@playwright/test";

// Deterministic backend double for browser specs: every request is answered locally.
const USER = {
  id: "u-1",
  email: "e2e@example.test",
  full_name: "E2E User",
  role: "TRADER",
  is_active: true,
};

const PORTFOLIO = {
  id: "p-1",
  user_id: USER.id,
  name: "Cartera E2E",
  investor_profile: "MODERATE",
  cash_balance_ars: 100000,
  cash_balance_usd: 500,
  total_market_value_ars: 250000,
  holdings: [],
};

function quote(ticker: string, name: string) {
  return {
    ticker,
    name,
    asset_type: "STOCK",
    currency: "ARS",
    last_price: 5000,
    change_pct: 1.5,
    change_nominal: 75,
    high_price: 5100,
    low_price: 4900,
    volume_shares: 1000,
    updated_at: "2026-01-02T15:00:00Z",
  };
}

const METRICS = [
  "# HELP http_requests_total Total HTTP requests",
  "# TYPE http_requests_total counter",
  'http_requests_total{status="200"} 12',
  "",
  "# HELP scheduler_runs_total Scheduler runs",
  "# TYPE scheduler_runs_total counter",
  "scheduler_runs_total 3",
  "",
].join("\n");

export async function mockApi(page: Page): Promise<void> {
  // Later routes take precedence over this catch-all.
  await page.route("**/api/v1/**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: USER }));
  await page.route("**/api/v1/portfolios", (route) => route.fulfill({ json: [PORTFOLIO] }));
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: {
        success: true,
        data: {
          quotes: [quote("GGAL", "Grupo Financiero Galicia"), quote("YPFD", "YPF S.A.")],
          ccl_rate: 1600,
          mep_rate: 1550,
          data_source: "E2E",
        },
      },
    }),
  );
  await page.route("http://localhost:5173/health", (route) =>
    route.fulfill({
      json: { status: "healthy", database: "connected", latency_ms: 3, environment: "test" },
    }),
  );
  await page.route("http://localhost:5173/metrics", (route) =>
    route.fulfill({ contentType: "text/plain", body: METRICS }),
  );
}

export async function signIn(page: Page): Promise<void> {
  await page.addInitScript(() => {
    localStorage.setItem("investai_access_token", "e2e-access");
    localStorage.setItem("investai_refresh_token", "e2e-refresh");
  });
}
