import { QueryClient } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RecentOrdersTable } from "@/components/orders/RecentOrdersTable";
import { AuditCompliancePanel } from "@/components/portfolios/AuditCompliancePanel";
import { FSMOrdersPreviewTable } from "@/components/portfolios/FSMOrdersPreviewTable";
import { HoldingsTable } from "@/components/portfolios/HoldingsTable";
import { PortfolioCard } from "@/components/portfolios/PortfolioCard";
import { PortfolioKPIHeader } from "@/components/portfolios/PortfolioKPIHeader";
import { PortfoliosView } from "@/components/portfolios/PortfoliosView";
import { RebalancePanel } from "@/components/portfolios/RebalancePanel";
import { apiClient } from "@/lib/apiClient";
import { inferAssetNativeCurrency } from "@/lib/formatters";
import { marketKeys } from "@/lib/queryKeys";
import { marketService } from "@/services/marketService";
import { orderService } from "@/services/orderService";
import { portfolioService } from "@/services/portfolioService";
import { renderWithProviders } from "@/test/render";
import type { Portfolio, RebalanceOrder, RiskAuditSnapshot } from "@/types/api";

vi.mock("@/services/marketService", () => ({
  marketService: {
    getMarketFreshness: vi.fn(),
    getLiveMarketFeed: vi.fn(),
    getCalibrated10YMetricsSync: vi.fn(),
  },
}));

vi.mock("@/services/portfolioService", () => ({
  portfolioService: {
    getPortfolios: vi.fn(),
    getPortfolioById: vi.fn(),
    getPortfolioSnapshots: vi.fn(),
    triggerAuditSnapshot: vi.fn(),
    simulateRebalance: vi.fn(),
  },
}));

vi.mock("@/services/orderService", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/orderService")>();
  return {
    orderService: {
      ...actual.orderService,
      createOrder: vi.fn(),
      executeOrder: vi.fn(),
      cancelOrder: vi.fn(),
    },
  };
});

const mockedGetFreshness = vi.mocked(marketService.getMarketFreshness);
const mockedGetFeed = vi.mocked(marketService.getLiveMarketFeed);
const mockedGetMetrics = vi.mocked(marketService.getCalibrated10YMetricsSync);
const mockedGetPortfolios = vi.mocked(portfolioService.getPortfolios);
const mockedGetSnapshots = vi.mocked(portfolioService.getPortfolioSnapshots);
const mockedSimulate = vi.mocked(portfolioService.simulateRebalance);
const mockedCreateOrder = vi.mocked(orderService.createOrder);
const mockedExecuteOrder = vi.mocked(orderService.executeOrder);
const mockedCancelOrder = vi.mocked(orderService.cancelOrder);

// Criterion 1 from docs/designs/L-08b/02-valuacion.md
const mixedPortfolio: Portfolio = {
  id: "pf-mixed-001",
  user_id: "user-test-001",
  name: "Cartera Mixta",
  investor_profile: "MODERATE",
  cash_balance_ars: "100000.00",
  cash_balance_usd: "200.00",
  total_market_value_ars: "1712875.00",
  total_market_value_usd: "978.79",
  total_cost_ars: "1197500.00",
  unrealized_pnl_ars: "65375.00",
  unrealized_pnl_pct: "5.46",
  subtotal_ars: "165000.00",
  subtotal_usd: "884.50",
  fx_ccl_used: "1750.00",
  fx_data_freshness: "LIVE",
  stale_tickers: ["AL30D"],
  warnings: [],
  valuation_status: "PARTIAL_STALE",
  holdings_count: 2,
  holdings: [
    {
      id: 1,
      portfolio_id: "pf-mixed-001",
      asset_ticker: "GGAL",
      quantity: "10",
      average_buy_price: "6000.00",
      current_price: "6500.00",
      price_unit: 1,
      price_freshness: "LIVE",
      price_is_real: true,
      market_value_native: "65000.00",
      total_cost_native: "60000.00",
      unrealized_pnl_native: "5000.00",
      market_value: "65000.00",
      total_cost: "60000.00",
      unrealized_pnl: "5000.00",
      unrealized_pnl_pct: "8.33",
      weight_pct: "3.79",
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
    {
      id: 2,
      portfolio_id: "pf-mixed-001",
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
      market_value: "1197875.00",
      total_cost: "1137500.00",
      unrealized_pnl: "60375.00",
      unrealized_pnl_pct: "5.31",
      weight_pct: "69.93",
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
};

describe("L-08b T-08b.4 portfolio valuation, alerts, rebalance, risk, and orders", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockedGetFreshness.mockResolvedValue({
      data_freshness: "LIVE",
      last_real_update_at: "2026-12-23T15:00:00Z",
      stale_after_seconds: 600,
      delayed_after_seconds: 60,
      age_seconds: 5,
      fx_data_freshness: "LIVE",
      fx_last_real_update_at: "2026-12-23T15:00:00Z",
    });
    mockedGetFeed.mockResolvedValue({
      quotes: [
        {
          ticker: "GGAL",
          name: "Galicia",
          asset_type: "STOCK",
          currency: "ARS",
          price_unit: 1,
          market_open: true,
          price_in_session: true,
          last_price: 6500,
          change_pct: 1,
          change_nominal: 65,
          updated_at: "2026-12-23T15:00:00Z",
          data_freshness: "LIVE",
          last_real_update_at: "2026-12-23T15:00:00Z",
        },
      ],
      ccl_rate: 1750,
      mep_rate: 1700,
      data_source: "YAHOO_LIVE",
      updated_at: "2026-12-23T15:00:00Z",
      is_market_open: true,
    });
    mockedGetMetrics.mockImplementation((ticker) => ({
      ticker,
      name: ticker,
      asset_type: ticker === "AL30D" ? "BOND" : "STOCK",
      currency: ticker === "AL30D" ? "USD" : "ARS",
      sector: ticker === "AL30D" ? "GOVERNMENT" : "FINANCIAL_SERVICES",
      reference_price: 0,
      history_start_date: "2016-11-01",
      history_years_available: 10,
      data_points_count: 2520,
      cagr_annualized: 0.15,
      volatility_annualized: 0.3,
      sharpe_ratio: 0.4,
      sortino_ratio: 0.5,
      max_drawdown: 0.3,
      beta_market: 1.0,
      var_95_daily: 0.03,
      composite_quant_return: 0.14,
    }));
  });

  it("prioritizes server currency in inferAssetNativeCurrency and excludes GD35 from USD defaults", () => {
    expect(inferAssetNativeCurrency("AL30D", "ARS")).toBe("ARS");
    expect(inferAssetNativeCurrency("GGAL", "USD")).toBe("USD");
    expect(inferAssetNativeCurrency("GD35")).toBe("ARS");
    expect(inferAssetNativeCurrency("AL30D")).toBe("USD");
  });

  it("renders Criterion 1 exact server totals and stale notice in PortfolioKPIHeader and HoldingsTable", async () => {
    renderWithProviders(
      <>
        <PortfolioKPIHeader portfolio={mixedPortfolio} />
        <HoldingsTable portfolio={mixedPortfolio} />
      </>,
    );

    expect(screen.getByText("$ 1.712.875,00")).toBeInTheDocument();
    expect(screen.getByText("US$ 978,79")).toBeInTheDocument();
    expect(screen.getByText("$ 1.197.500,00")).toBeInTheDocument();
    expect(screen.getByText("$ 65.375,00")).toBeInTheDocument();
    expect(screen.getByText("+5.46%")).toBeInTheDocument();
    expect(screen.queryByText("$ 133.450,00")).not.toBeInTheDocument();

    expect(screen.getByRole("status")).toHaveTextContent(
      "Valuación parcial con precios de referencia (sin cotización real vigente: AL30D).",
    );
    expect(screen.getByText("US$ 68,45 c/100 VN")).toBeInTheDocument();
    expect(screen.getByText("US$ 684,50")).toBeInTheDocument();
    expect(screen.getByLabelText("Sin cotización real vigente")).toHaveTextContent(
      "Sin precio real",
    );
  });

  it("shows FX_UNAVAILABLE alert and separate native subtotals without summing ARS and USD", async () => {
    const fxUnavailablePortfolio: Portfolio = {
      ...mixedPortfolio,
      valuation_status: "FX_UNAVAILABLE",
      total_market_value_ars: null,
      total_market_value_usd: null,
      total_cost_ars: null,
      unrealized_pnl_ars: null,
      unrealized_pnl_pct: null,
      holdings: mixedPortfolio.holdings?.map((h) => ({ ...h, weight_pct: null })),
    };
    mockedGetPortfolios.mockResolvedValue([fxUnavailablePortfolio]);

    renderWithProviders(
      <>
        <PortfolioKPIHeader portfolio={fxUnavailablePortfolio} />
        <HoldingsTable portfolio={fxUnavailablePortfolio} />
        <PortfolioCard portfolio={fxUnavailablePortfolio} />
        <PortfoliosView onOpenAuthModal={vi.fn()} />
      </>,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Sin tipo de cambio CCL real disponible: los saldos en ARS y USD se informan por separado.",
    );
    expect(screen.getAllByText(/\$ 165\.000,00/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText(/US\$ 884,50/).length).toBeGreaterThanOrEqual(2);
    expect(await screen.findByText("Sin CCL real")).toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(2);
  });

  it("shows alert when useMarketFreshness fails and row status when scale_warning is present", async () => {
    mockedGetFreshness.mockRejectedValue(new Error("network down"));
    const warnPortfolio: Portfolio = {
      ...mixedPortfolio,
      valuation_status: "OK",
      stale_tickers: [],
      holdings: mixedPortfolio.holdings?.slice(0, 1).map((h) => ({
        ...h,
        asset_ticker: "TX26",
        price_unit: 100,
        scale_warning: "Revisar escala",
      })),
    };

    renderWithProviders(
      <>
        <PortfolioKPIHeader portfolio={warnPortfolio} />
        <HoldingsTable portfolio={warnPortfolio} />
      </>,
    );

    const alerts = await screen.findAllByRole("alert", {}, { timeout: 3000 });
    expect(
      alerts.some((el) =>
        el.textContent?.includes(
          "No se pudo verificar la frescura de precios con el servidor. Las valuaciones pueden estar desactualizadas.",
        ),
      ),
    ).toBe(true);
    expect(
      alerts.some((el) =>
        el.textContent?.includes(
          "No se pudo verificar la frescura de precios con el servidor. Las cotizaciones pueden estar desactualizadas.",
        ),
      ),
    ).toBe(true);
    expect(screen.getByRole("status")).toHaveTextContent(
      "Revisar escala de precio: este bono cotiza cada 100 VN en BYMA.",
    );
  });

  it("renders RULE_DATA_001 notice and RULE_FI_001 100% in AuditCompliancePanel", async () => {
    const bondSnapshot: RiskAuditSnapshot = {
      id: "snap-bonds-001",
      portfolio_id: "pf-bonds-001",
      compliance_status: "NON_COMPLIANT",
      total_rules_evaluated: 2,
      critical_alerts_count: 0,
      created_at: "2026-12-23T15:00:00Z",
      report_payload: {
        total_rules_evaluated: 2,
        passed_rules_count: 1,
        warning_alerts_count: 1,
        results: [
          {
            rule_id: "RULE_FI_001",
            rule_name: "Asignación de Renta Fija",
            severity: "INFO",
            passed: true,
            message: "Renta fija actual: 100,00 %.",
            details: { current_fixed_income_pct: 100.0 },
          },
          {
            rule_id: "RULE_DATA_001",
            rule_name: "Frescura de Cotizaciones y Tipo de Cambio",
            severity: "WARNING",
            passed: false,
            message: "Evaluación calculada con datos no vigentes.",
            details: { stale_tickers: ["AL30", "GD30D"] },
          },
        ],
      },
    };
    mockedGetSnapshots.mockResolvedValue([bondSnapshot]);

    renderWithProviders(
      <AuditCompliancePanel portfolio={{ ...mixedPortfolio, id: "pf-bonds-001" }} />,
    );

    expect(
      await screen.findByText(
        "Evaluación calculada con precios sin cotización real vigente en: AL30, GD30D.",
      ),
    ).toBeInTheDocument();
  });

  it("uses server currency in FSMOrdersPreviewTable and excludes non-executable orders in RebalancePanel", async () => {
    const user = userEvent.setup();
    const orders: RebalanceOrder[] = [
      {
        portfolio_id: mixedPortfolio.id,
        ticker: "GGAL",
        side: "BUY",
        currency: "ARS",
        price_unit: 1,
        is_executable: true,
        price_freshness: "LIVE",
        current_weight: 3.79,
        target_weight: 50,
        delta_weight: 46.21,
        delta_amount: 65000,
        estimated_shares: 10,
        price_used: 6500,
        status: "PENDING",
      },
      {
        portfolio_id: mixedPortfolio.id,
        ticker: "AL30D",
        side: "SELL",
        currency: "USD",
        price_unit: 100,
        is_executable: false,
        price_freshness: "STALE",
        current_weight: 69.93,
        target_weight: 50,
        delta_weight: -19.93,
        delta_amount: 68.45,
        estimated_shares: 0,
        price_used: 68.45,
        status: "PENDING",
      },
    ];

    renderWithProviders(<FSMOrdersPreviewTable orders={orders} baseCurrency="ARS" />);
    expect(screen.getByText("US$ 68,45 c/100 VN")).toBeInTheDocument();

    mockedSimulate.mockResolvedValueOnce({
      portfolio_id: mixedPortfolio.id,
      needs_rebalancing: true,
      total_portfolio_value: 1712875,
      base_currency: "ARS",
      breached_tickers: ["GGAL", "AL30D"],
      orders,
      generated_at: "2026-12-23T15:00:00Z",
    });
    mockedCreateOrder.mockResolvedValueOnce({
      id: "ord-reb-1",
      portfolio_id: mixedPortfolio.id,
      ticker: "GGAL",
      side: "BUY",
      order_type: "MARKET",
      currency: "ARS",
      quantity: 10,
      price: 6500,
      gross_amount: 65000,
      total_fees: 458.25,
      net_amount: 65458.25,
      status: "CREATED",
      created_at: "2026-12-23T15:00:00Z",
    });
    mockedExecuteOrder.mockResolvedValueOnce({
      id: "ord-reb-1",
      portfolio_id: mixedPortfolio.id,
      ticker: "GGAL",
      side: "BUY",
      order_type: "MARKET",
      currency: "ARS",
      quantity: 10,
      price: 6500,
      gross_amount: 65000,
      total_fees: 458.25,
      net_amount: 65458.25,
      status: "EXECUTED",
      created_at: "2026-12-23T15:00:00Z",
    });

    renderWithProviders(<RebalancePanel portfolio={mixedPortfolio} />);
    expect(
      screen.getByText(
        "Las especies sin cotización real vigente (AL30D) se excluyen de la ejecución automática.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Simular Rebalanceo 10Y/ }));
    const execBtn = await screen.findByRole("button", { name: /Ejecutar Órdenes de Rebalanceo/ });
    await user.click(execBtn);

    await waitFor(() => expect(mockedCreateOrder).toHaveBeenCalledTimes(1));
    expect(mockedCreateOrder).toHaveBeenCalledWith(
      expect.objectContaining({
        ticker: "GGAL",
        order_type: "MARKET",
        price: null,
        currency: "ARS",
      }),
    );
  });

  it("does not flag a live-priced line as unpriced just because it is not executable", () => {
    renderWithProviders(
      <FSMOrdersPreviewTable
        baseCurrency="ARS"
        orders={[
          {
            portfolio_id: mixedPortfolio.id,
            ticker: "GGAL",
            side: "HOLD",
            currency: "ARS",
            price_unit: 1,
            is_executable: false,
            price_freshness: "LIVE",
            current_weight: 50,
            target_weight: 50,
            delta_weight: 0,
            delta_amount: 0,
            estimated_shares: 0,
            price_used: 6500,
            status: "PENDING",
          },
        ]}
      />,
    );
    expect(screen.getByText("GGAL")).toBeInTheDocument();
    expect(screen.queryByText("Sin precio real")).not.toBeInTheDocument();
  });

  it("shows a diagnostic line without a real price as unpriced, not as a pending order at zero", () => {
    renderWithProviders(
      <FSMOrdersPreviewTable
        baseCurrency="ARS"
        orders={[
          {
            portfolio_id: mixedPortfolio.id,
            ticker: "AL30",
            side: "SELL",
            currency: "ARS",
            price_unit: 100,
            is_executable: false,
            price_freshness: "STALE",
            current_weight: 63.07,
            target_weight: 45.29,
            delta_weight: -17.78,
            delta_amount: 0,
            estimated_shares: 0,
            price_used: 0,
            status: "PENDING",
          },
        ]}
      />,
    );
    expect(screen.queryByText(/\$ 0,00/)).not.toBeInTheDocument();
    expect(screen.queryByText("PENDING")).not.toBeInTheDocument();
    expect(screen.getByText("No ejecutable")).toBeInTheDocument();
  });

  it("explains that rebalancing needs a real CCL instead of claiming there are no holdings", () => {
    renderWithProviders(
      <RebalancePanel
        portfolio={{
          ...mixedPortfolio,
          total_market_value_ars: null,
          valuation_status: "FX_UNAVAILABLE",
          holdings: mixedPortfolio.holdings?.map((h) => ({ ...h, weight_pct: null })),
        }}
      />,
    );
    expect(screen.getByText(/Sin tipo de cambio CCL real disponible/)).toBeInTheDocument();
    expect(screen.queryByText(/no registra posiciones/)).not.toBeInTheDocument();
  });

  it("blocks the batch and explains why when the market is closed", async () => {
    const user = userEvent.setup();
    const feed = await marketService.getLiveMarketFeed("ALL");
    mockedGetFeed.mockResolvedValue({
      ...feed,
      quotes: feed.quotes.map((q) => ({ ...q, market_open: false })),
    });
    mockedSimulate.mockResolvedValueOnce({
      portfolio_id: mixedPortfolio.id,
      needs_rebalancing: true,
      total_portfolio_value: 1712875,
      base_currency: "ARS",
      breached_tickers: ["GGAL"],
      orders: [
        {
          portfolio_id: mixedPortfolio.id,
          ticker: "GGAL",
          side: "BUY",
          currency: "ARS",
          price_unit: 1,
          is_executable: true,
          price_freshness: "LIVE",
          current_weight: 3.79,
          target_weight: 50,
          delta_weight: 46.21,
          delta_amount: 65000,
          estimated_shares: 10,
          price_used: 6500,
          status: "PENDING",
        },
      ],
      generated_at: "2026-12-23T15:00:00Z",
    });
    renderWithProviders(<RebalancePanel portfolio={mixedPortfolio} />);
    await user.click(screen.getByRole("button", { name: /Simular Rebalanceo 10Y/ }));

    expect(await screen.findByText(/Mercado cerrado o sin precios de esta rueda/)).toBeVisible();
    expect(screen.getByRole("button", { name: /Ejecutar Órdenes de Rebalanceo/ })).toBeDisabled();
  });

  it("maps server currency, order_type, limit_price, and |delta_amount| gross in orderService and RecentOrdersTable", async () => {
    vi.spyOn(apiClient, "get").mockResolvedValueOnce({
      data: [
        {
          id: "ord-usd-1",
          portfolio_id: mixedPortfolio.id,
          ticker: "CUSTOMD",
          side: "BUY",
          currency: "USD",
          order_type: "LIMIT",
          limit_price: "70.00",
          estimated_shares: 1000,
          price_used: "68.45",
          delta_amount: "-684.50",
          status: "FILLED",
          created_at: "2026-12-23T15:00:00Z",
        },
      ],
    });

    const records = await orderService.getRecentOrders(mixedPortfolio.id);
    expect(records[0]).toMatchObject({
      currency: "USD",
      order_type: "LIMIT",
      limit_price: 70,
      gross_amount: 684.5,
      status: "FILLED",
    });

    renderWithProviders(<RecentOrdersTable orders={records} />);
    expect(screen.getByText("LIMIT")).toBeInTheDocument();
    expect(screen.getByText("USD")).toBeInTheDocument();
    // Gross 684.50 -> broker 3.42, VAT 0.72, market 0.68 -> totalFees 4.82 -> net BUY 689.32
    expect(screen.getByText("US$ 689,32")).toBeInTheDocument();
  });

  it("Criterion 5: HoldingsTable renders alert and hides LIVE banner when useMarketFreshness fails even with prior LIVE cache", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    queryClient.setQueryData(
      marketKeys.freshness(),
      {
        data_freshness: "LIVE",
        last_real_update_at: "2026-12-26T15:00:00Z",
        stale_after_seconds: 600,
        delayed_after_seconds: 60,
        age_seconds: 5,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-12-26T15:00:00Z",
      },
      { updatedAt: Date.now() - 60_000 },
    );
    mockedGetFreshness.mockRejectedValue(new Error("freshness down"));

    const livePortfolio: Portfolio = {
      ...mixedPortfolio,
      valuation_status: "OK",
      stale_tickers: [],
      holdings: mixedPortfolio.holdings?.slice(0, 1),
    };

    renderWithProviders(<HoldingsTable portfolio={livePortfolio} />, { queryClient });

    const alert = await screen.findByRole("alert", {}, { timeout: 3000 });
    expect(alert).toHaveTextContent(
      "No se pudo verificar la frescura de precios con el servidor. Las cotizaciones pueden estar desactualizadas.",
    );
    expect(screen.queryByText(/Precios MTM/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/EN VIVO/i)).not.toBeInTheDocument();
  });

  it("Criterion 6: RebalancePanel shows simulated notice for MODERATE and hides it for EQUAL_WEIGHT", async () => {
    const user = userEvent.setup();
    const simNotice =
      "Los pesos objetivo se calcularon con retornos simulados (modelo factorial calibrado), no con historia real de mercado.";

    mockedSimulate
      .mockResolvedValueOnce({
        portfolio_id: mixedPortfolio.id,
        needs_rebalancing: false,
        total_portfolio_value: 1712875,
        base_currency: "ARS",
        breached_tickers: [],
        orders: [],
        generated_at: "2026-12-26T15:00:00Z",
        strategy_used: "MODERATE",
        returns_source: "SIMULATED_10Y_FACTOR_MODEL",
        is_simulated_data: true,
        simulation_notice: simNotice,
      })
      .mockResolvedValueOnce({
        portfolio_id: mixedPortfolio.id,
        needs_rebalancing: false,
        total_portfolio_value: 1712875,
        base_currency: "ARS",
        breached_tickers: [],
        orders: [],
        generated_at: "2026-12-26T15:00:00Z",
        strategy_used: "EQUAL_WEIGHT",
        returns_source: "EQUAL_WEIGHT",
        is_simulated_data: false,
        simulation_notice: null,
      });

    renderWithProviders(<RebalancePanel portfolio={mixedPortfolio} />);
    expect(
      screen.getByText("Parámetros calibrados de referencia (no historia real)"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Moderado \(Risk Parity 10Y\)/ }));
    expect(
      screen
        .getByText(
          "Los pesos objetivo se calculan con retornos simulados (modelo factorial calibrado), no con historia real de mercado.",
        )
        .closest('[role="status"]'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Simular Rebalanceo 10Y/ }));
    expect(await screen.findByText(simNotice)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Equiponderado \(1\/N\)/ }));
    expect(screen.queryByText(/retornos simulados/)).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Simular Rebalanceo 10Y/ }));
    await waitFor(() => expect(mockedSimulate).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/retornos simulados/)).not.toBeInTheDocument();
  });

  it("Criterion 8: RebalancePanel skips executed lines, reuses key on network failure, and rotates key after cancel", async () => {
    const user = userEvent.setup();
    const twoLineOrders: RebalanceOrder[] = [
      {
        portfolio_id: mixedPortfolio.id,
        ticker: "GGAL",
        side: "BUY",
        currency: "ARS",
        price_unit: 1,
        is_executable: true,
        price_freshness: "LIVE",
        current_weight: 10,
        target_weight: 50,
        delta_weight: 40,
        delta_amount: 65000,
        estimated_shares: 10,
        price_used: 6500,
        status: "PENDING",
      },
      {
        portfolio_id: mixedPortfolio.id,
        ticker: "YPFD",
        side: "BUY",
        currency: "ARS",
        price_unit: 1,
        is_executable: true,
        price_freshness: "LIVE",
        current_weight: 10,
        target_weight: 50,
        delta_weight: 40,
        delta_amount: 60000,
        estimated_shares: 2,
        price_used: 30000,
        status: "PENDING",
      },
    ];

    mockedSimulate.mockResolvedValueOnce({
      portfolio_id: mixedPortfolio.id,
      needs_rebalancing: true,
      total_portfolio_value: 1712875,
      base_currency: "ARS",
      breached_tickers: ["GGAL", "YPFD"],
      orders: twoLineOrders,
      generated_at: "2026-12-26T15:00:00Z",
    });

    // Attempt 1: line 1 (GGAL) executes, line 2 (YPFD) fails createOrder (network error)
    mockedCreateOrder
      .mockResolvedValueOnce({
        id: "ord-1",
        portfolio_id: mixedPortfolio.id,
        ticker: "GGAL",
        side: "BUY",
        order_type: "MARKET",
        currency: "ARS",
        quantity: 10,
        price: 6500,
        gross_amount: 65000,
        total_fees: 458.25,
        net_amount: 65458.25,
        status: "CREATED",
        created_at: "2026-12-26T15:00:00Z",
      })
      .mockRejectedValueOnce(new Error("Network error on YPFD"))
      // Attempt 2: line 2 (YPFD) creates order, execute fails, cancel succeeds
      .mockResolvedValueOnce({
        id: "ord-2-cancelled",
        portfolio_id: mixedPortfolio.id,
        ticker: "YPFD",
        side: "BUY",
        order_type: "MARKET",
        currency: "ARS",
        quantity: 2,
        price: 30000,
        gross_amount: 60000,
        total_fees: 423,
        net_amount: 60423,
        status: "CREATED",
        created_at: "2026-12-26T15:00:00Z",
      })
      // Attempt 3: line 2 (YPFD) succeeds with a new key
      .mockResolvedValueOnce({
        id: "ord-2-final",
        portfolio_id: mixedPortfolio.id,
        ticker: "YPFD",
        side: "BUY",
        order_type: "MARKET",
        currency: "ARS",
        quantity: 2,
        price: 30000,
        gross_amount: 60000,
        total_fees: 423,
        net_amount: 60423,
        status: "CREATED",
        created_at: "2026-12-26T15:00:00Z",
      });

    mockedExecuteOrder
      .mockResolvedValueOnce({
        id: "ord-1",
        portfolio_id: mixedPortfolio.id,
        ticker: "GGAL",
        side: "BUY",
        order_type: "MARKET",
        currency: "ARS",
        quantity: 10,
        price: 6500,
        gross_amount: 65000,
        total_fees: 458.25,
        net_amount: 65458.25,
        status: "EXECUTED",
        created_at: "2026-12-26T15:00:00Z",
      })
      .mockRejectedValueOnce(new Error("Execute failed"))
      .mockResolvedValueOnce({
        id: "ord-2-final",
        portfolio_id: mixedPortfolio.id,
        ticker: "YPFD",
        side: "BUY",
        order_type: "MARKET",
        currency: "ARS",
        quantity: 2,
        price: 30000,
        gross_amount: 60000,
        total_fees: 423,
        net_amount: 60423,
        status: "EXECUTED",
        created_at: "2026-12-26T15:00:00Z",
      });

    mockedCancelOrder.mockResolvedValueOnce({
      id: "ord-2-cancelled",
      portfolio_id: mixedPortfolio.id,
      ticker: "YPFD",
      side: "BUY",
      order_type: "MARKET",
      currency: "ARS",
      quantity: 2,
      price: 30000,
      gross_amount: 60000,
      total_fees: 423,
      net_amount: 60423,
      status: "CANCELLED",
      created_at: "2026-12-26T15:00:00Z",
    });

    renderWithProviders(<RebalancePanel portfolio={mixedPortfolio} />);
    await user.click(screen.getByRole("button", { name: /Simular Rebalanceo 10Y/ }));
    await user.click(await screen.findByRole("button", { name: /Ejecutar Órdenes de Rebalanceo/ }));

    expect(await screen.findByText(/Falló YPFD/)).toBeInTheDocument();
    expect(mockedCreateOrder).toHaveBeenCalledTimes(2);
    const ypfdKeyAttempt1 = mockedCreateOrder.mock.calls[1]?.[0].idempotency_key;
    expect(ypfdKeyAttempt1).toBeTruthy();

    // Retry 1: GGAL (line 1) must NOT be resent; YPFD (line 2) reuses same key
    await user.click(screen.getByRole("button", { name: /Ejecutar Órdenes de Rebalanceo \(1\)/ }));
    await waitFor(() =>
      expect(mockedCancelOrder).toHaveBeenCalledWith("ord-2-cancelled", "Rebalanceo detenido"),
    );
    expect(mockedCreateOrder).toHaveBeenCalledTimes(3);
    expect(mockedCreateOrder.mock.calls[2]?.[0].ticker).toBe("YPFD");
    const ypfdKeyAttempt2 = mockedCreateOrder.mock.calls[2]?.[0].idempotency_key;
    expect(ypfdKeyAttempt2).toBe(ypfdKeyAttempt1);

    // Retry 2 after cancelOrder succeeded: YPFD must get a NEW key
    await user.click(screen.getByRole("button", { name: /Ejecutar Órdenes de Rebalanceo \(1\)/ }));
    expect(await screen.findByText(/Se ejecutaron y liquidaron 1 órdenes/)).toBeInTheDocument();
    expect(mockedCreateOrder).toHaveBeenCalledTimes(4);
    expect(mockedCreateOrder.mock.calls[3]?.[0].ticker).toBe("YPFD");
    const ypfdKeyAttempt3 = mockedCreateOrder.mock.calls[3]?.[0].idempotency_key;
    expect(ypfdKeyAttempt3).toBeTruthy();
    expect(ypfdKeyAttempt3).not.toBe(ypfdKeyAttempt2);
  });
});
