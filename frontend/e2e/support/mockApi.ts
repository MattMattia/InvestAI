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
  total_market_value_ars: 1400000,
  total_market_value_usd: 875,
  total_cost_ars: 1250000,
  unrealized_pnl_ars: 50000,
  unrealized_pnl_pct: "4.00",
  subtotal_ars: 600000,
  subtotal_usd: 500,
  fx_ccl_used: "1600.00",
  fx_data_freshness: "LIVE",
  stale_tickers: [],
  warnings: [],
  valuation_status: "OK",
  holdings_count: 1,
  holdings: [],
};

const PORTFOLIO_DETAIL = {
  ...PORTFOLIO,
  holdings: [
    {
      id: 1,
      portfolio_id: PORTFOLIO.id,
      asset_ticker: "GGAL",
      quantity: "100",
      average_buy_price: "4500",
      current_price: "5000",
      price_unit: 1,
      price_freshness: "LIVE",
      price_is_real: true,
      market_value_native: "500000",
      total_cost_native: "450000",
      unrealized_pnl_native: "50000",
      total_cost: "450000",
      market_value: "500000",
      unrealized_pnl: "50000",
      unrealized_pnl_pct: "11.11",
      market_value_usd: "312.50",
      weight_pct: "35.71",
      scale_warning: null,
      asset: {
        ticker: "GGAL",
        name: "Grupo Financiero Galicia",
        asset_type: "EQUITY",
        currency: "ARS",
        sector: "FINANCIAL_SERVICES",
        market: "BYMA",
        price_unit: 1,
      },
    },
  ],
};

function quote(ticker: string, name: string, dataFreshness = "LIVE") {
  return {
    ticker,
    name,
    asset_type: "STOCK",
    currency: "ARS",
    price_unit: 1,
    market_calendar: "BYMA_EQUITY",
    session_state: "CORE",
    market_open: true,
    price_in_session: true,
    last_price: 5000,
    change_pct: 1.5,
    change_nominal: 75,
    high_price: 5100,
    low_price: 4900,
    volume_shares: 1000,
    updated_at: "2026-01-02T15:00:00Z",
    data_source: "YAHOO_LIVE",
    data_freshness: dataFreshness,
    last_real_update_at: "2026-01-02T15:00:00Z",
  };
}

function cedearOpenQuote() {
  return {
    ticker: "SPY",
    name: "SPDR S&P 500 ETF Trust (CEDEAR 60:1)",
    asset_type: "CEDEAR",
    currency: "ARS",
    price_unit: 1,
    market_calendar: "BYMA_EQUITY",
    session_state: "CORE",
    market_open: true,
    price_in_session: true,
    last_price: 21680,
    change_pct: 0.84,
    change_nominal: 180,
    high_price: 21750,
    low_price: 21450,
    volume_shares: 410400,
    updated_at: "2026-01-02T15:00:00Z",
    data_source: "YAHOO_LIVE",
    data_freshness: "LIVE",
    last_real_update_at: "2026-01-02T15:00:00Z",
    overnight_gap: {
      ticker: "SPY",
      underlying_ticker: "SPY",
      ratio: 60,
      theoretical_price_ars: null,
      gap_nominal_ars: null,
      gap_pct: null,
      byma_close_ars: 21500,
      byma_close_at: "2026-01-01T21:00:00Z",
      us_price_usd: null,
      us_price_at: null,
      us_price_session: null,
      us_current_session: "CORE",
      ccl_rate: 1600,
      ccl_observed_at: "2026-01-02T15:00:00Z",
      overnight_source_available: true,
      gap_reason: "BYMA_MARKET_OPEN",
      informational_only: true,
    },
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
  await page.routeWebSocket("**/ws/market**", (ws) => {
    ws.close({ code: 1000, reason: "mocked" });
  });
  // Later routes take precedence over this catch-all.
  await page.route("**/api/v1/**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: USER }));
  await page.route("**/api/v1/portfolios", (route) => route.fulfill({ json: [PORTFOLIO] }));
  await page.route("**/api/v1/portfolios/p-1", (route) =>
    route.fulfill({ json: PORTFOLIO_DETAIL }),
  );
  await page.route("**/api/v1/market/freshness**", (route) =>
    route.fulfill({
      json: {
        success: true,
        data: {
          data_freshness: "LIVE",
          last_real_update_at: "2026-01-02T15:00:00Z",
          stale_after_seconds: 300,
          delayed_after_seconds: 60,
          age_seconds: 5,
          fx_data_freshness: "LIVE",
          fx_last_real_update_at: "2026-01-02T15:00:00Z",
        },
        meta: { request_id: "e2e-freshness" },
      },
    }),
  );
  await page.route("**/api/v1/market/live-quotes**", (route) =>
    route.fulfill({
      json: {
        success: true,
        data: {
          quotes: [
            quote("GGAL", "Grupo Financiero Galicia"),
            quote("YPFD", "YPF S.A."),
            cedearOpenQuote(),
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
          data_freshness: "LIVE",
          last_real_update_at: "2026-01-02T15:00:00Z",
          stale_after_seconds: 300,
          delayed_after_seconds: 60,
          age_seconds: 5,
          fx_data_freshness: "LIVE",
          fx_last_real_update_at: "2026-01-02T15:00:00Z",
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
