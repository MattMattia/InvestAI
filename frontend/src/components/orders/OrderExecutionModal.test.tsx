import { QueryClient } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OrderExecutionModal } from "@/components/orders/OrderExecutionModal";
import { marketKeys, orderKeys } from "@/lib/queryKeys";
import { type LiveMarketFeedPayload, marketService } from "@/services/marketService";
import { orderService } from "@/services/orderService";
import { portfolioService } from "@/services/portfolioService";
import { renderWithProviders } from "@/test/render";
import type { MarketQuote, OrderRecord, Portfolio } from "@/types/api";

vi.mock("@/services/portfolioService", () => ({
  portfolioService: {
    getPortfolios: vi.fn(),
    getPortfolioById: vi.fn(),
    createPortfolio: vi.fn(),
    simulateRebalance: vi.fn(),
    getPortfolioSnapshots: vi.fn(),
    triggerAuditSnapshot: vi.fn(),
    updatePortfolio: vi.fn(),
    deletePortfolio: vi.fn(),
  },
}));

vi.mock("@/services/orderService", () => ({
  orderService: {
    createOrder: vi.fn(),
    executeOrder: vi.fn(),
    cancelOrder: vi.fn(),
    getRecentOrders: vi.fn(),
  },
}));

vi.mock("@/services/marketService", () => ({
  marketService: {
    getLiveMarketFeed: vi.fn(),
    getMarketFreshness: vi.fn(),
    getCalibrated10YMetricsSync: vi.fn(),
  },
}));

const mockedGetPortfolios = vi.mocked(portfolioService.getPortfolios);
const mockedGetPortfolioById = vi.mocked(portfolioService.getPortfolioById);
const mockedCreateOrder = vi.mocked(orderService.createOrder);
const mockedExecuteOrder = vi.mocked(orderService.executeOrder);
const mockedGetLiveMarketFeed = vi.mocked(marketService.getLiveMarketFeed);

function makeQuote(overrides: Partial<MarketQuote> = {}): MarketQuote {
  return {
    ticker: "GGAL",
    name: "Grupo Financiero Galicia S.A.",
    asset_type: "STOCK",
    currency: "ARS",
    price_unit: 1,
    market_open: true,
    price_in_session: true,
    last_price: 6500,
    change_pct: 1.5,
    change_nominal: 96,
    updated_at: "2026-12-23T15:00:00Z",
    data_freshness: "LIVE",
    last_real_update_at: "2026-12-23T15:00:00Z",
    ...overrides,
  };
}

function makeFeed(
  quotes: MarketQuote[],
  overrides: Partial<LiveMarketFeedPayload> = {},
): LiveMarketFeedPayload {
  return {
    quotes,
    ccl_rate: 1750,
    mep_rate: 1700,
    data_source: "YAHOO_LIVE",
    updated_at: "2026-12-23T15:00:00Z",
    is_market_open: true,
    data_freshness: "LIVE",
    last_real_update_at: "2026-12-23T15:00:00Z",
    ...overrides,
  };
}

const basePortfolio: Portfolio = {
  id: "pf-order-001",
  user_id: "user-test-001",
  name: "Cartera Operativa",
  investor_profile: "MODERATE",
  cash_balance_ars: 2000000,
  cash_balance_usd: 1000,
  holdings: [
    {
      id: 1,
      portfolio_id: "pf-order-001",
      asset_ticker: "GGAL",
      quantity: 5,
      average_buy_price: 4500,
      current_price: 5000,
      price_unit: 1,
      asset: {
        ticker: "GGAL",
        name: "Galicia",
        asset_type: "EQUITY",
        currency: "ARS",
        sector: "FINANCIAL_SERVICES",
        market: "BYMA",
        price_unit: 1,
      },
    },
  ],
};

const executedOrder = (side: "BUY" | "SELL"): OrderRecord => ({
  id: "ord-test-001",
  portfolio_id: basePortfolio.id,
  ticker: "GGAL",
  side,
  order_type: "MARKET",
  currency: "ARS",
  limit_price: null,
  quantity: side === "BUY" ? 10 : 2,
  price: 6500,
  gross_amount: side === "BUY" ? 65000 : 13000,
  total_fees: side === "BUY" ? 458.25 : 91.65,
  net_amount: side === "BUY" ? 65458.25 : 12908.35,
  status: "EXECUTED",
  created_at: "2026-12-23T15:00:00Z",
});

describe("OrderExecutionModal", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockedGetPortfolios.mockResolvedValue([basePortfolio]);
    mockedGetPortfolioById.mockResolvedValue(basePortfolio);
    mockedGetLiveMarketFeed.mockResolvedValue(
      makeFeed([
        makeQuote({ ticker: "GGAL", last_price: 6500 }),
        makeQuote({
          ticker: "AL30",
          name: "Bono República Argentina Step Up 2030 (ARS)",
          asset_type: "BOND",
          currency: "ARS",
          price_unit: 100,
          last_price: 0,
          data_freshness: "STALE",
          last_real_update_at: null,
        }),
        makeQuote({
          ticker: "GD30D",
          name: "Bono Global 2030 (USD)",
          asset_type: "BOND",
          currency: "USD",
          price_unit: 100,
          last_price: 0,
          data_freshness: "STALE",
          last_real_update_at: null,
        }),
      ]),
    );
  });

  it("ignores fabricated initialPrice in MARKET mode, shows server price, and sends price: null", async () => {
    const user = userEvent.setup();
    const order = executedOrder("BUY");
    mockedCreateOrder.mockResolvedValueOnce({ ...order, status: "CREATED" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPrice={1}
        initialPortfolioId={basePortfolio.id}
      />,
    );

    expect(await screen.findByText(/Precio servidor: \$ 6\.500,00/)).toBeInTheDocument();
    expect(
      screen.getByText("Estimación pre-trade; el servidor liquida al último precio real vigente."),
    ).toBeInTheDocument();
    // Gross for 10 * 6500 = $ 65.000,00; broker 325,00; VAT 68,25; market 65,00; net BUY 65.458,25
    expect(screen.getByText("$ 65.000,00")).toBeInTheDocument();
    expect(screen.getByText("$ 325,00")).toBeInTheDocument();
    expect(screen.getByText("$ 68,25")).toBeInTheDocument();
    expect(screen.getByText("$ 65,00")).toBeInTheDocument();
    expect(screen.getByText("$ 65.458,25")).toBeInTheDocument();

    const submitBtn = screen.getByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);

    await waitFor(() => {
      expect(mockedCreateOrder).toHaveBeenCalledWith(
        expect.objectContaining({
          portfolio_id: basePortfolio.id,
          ticker: "GGAL",
          side: "BUY",
          order_type: "MARKET",
          quantity: 10,
          price: null,
          currency: "ARS",
        }),
      );
    });
    expect(mockedExecuteOrder).toHaveBeenCalledWith(order.id);
    expect(await screen.findByText("Orden Ejecutada y Liquidada en Cartera")).toBeInTheDocument();
  });

  it("blocks MARKET for AL30 without real price and computes c/100 VN with ROUND_HALF_UP in LIMIT", async () => {
    const user = userEvent.setup();
    mockedCreateOrder.mockResolvedValueOnce({
      ...executedOrder("BUY"),
      ticker: "AL30",
      order_type: "LIMIT",
      limit_price: 83870,
      price: 83870,
      quantity: 1000,
      gross_amount: 838700,
      total_fees: 5912.84,
      net_amount: 844612.84,
      status: "CREATED",
    });

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="AL30"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    expect(
      await screen.findByText(
        "Orden a mercado bloqueada: AL30 no tiene cotización real vigente en el servidor.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Precio servidor: Sin cotización real/)).toBeInTheDocument();
    const blockedBtn = screen.getByRole("button", { name: /Confirmar Compra/ });
    expect(blockedBtn).toBeDisabled();
    expect(blockedBtn).toHaveAttribute("aria-disabled", "true");

    await user.click(screen.getByRole("button", { name: "LÍMITE" }));
    expect(
      screen.getByText(
        "Sin cotización real vigente para AL30: la orden límite solo puede guardarse como pendiente y no se ejecutará ahora.",
      ),
    ).toBeInTheDocument();

    const qtyInput = screen.getByLabelText("Cantidad (Nominal):");
    await user.clear(qtyInput);
    await user.type(qtyInput, "1000");

    const limitInput = screen.getByLabelText(/Precio Límite \(c\/100 VN\)/);
    await user.clear(limitInput);
    await user.type(limitInput, "83870");

    const autoExec = screen.getByRole("checkbox");
    expect(autoExec).not.toBeChecked();
    expect(autoExec).toBeDisabled();

    // (1000 / 100) * 83870 = 838.700,00; broker = 4.193,50; VAT = 880,635 -> 880,64; market = 838,70; net = 844.612,84
    expect(screen.getByText("$ 838.700,00")).toBeInTheDocument();
    expect(screen.getByText("$ 880,64")).toBeInTheDocument();
    expect(screen.getByText("$ 844.612,84")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Confirmar Compra/ }));
    await waitFor(() => {
      expect(mockedCreateOrder).toHaveBeenCalledWith(
        expect.objectContaining({
          ticker: "AL30",
          order_type: "LIMIT",
          quantity: 1000,
          price: 83870,
        }),
      );
    });
    expect(mockedExecuteOrder).not.toHaveBeenCalled();
  });

  it("disables auto-execute and shows status banner when market is closed or price is not from current session", async () => {
    mockedGetLiveMarketFeed.mockResolvedValueOnce(
      makeFeed([
        makeQuote({
          ticker: "GGAL",
          last_price: 6500,
          market_open: false,
          price_in_session: false,
          data_freshness: "STALE",
          last_real_update_at: "2026-12-22T20:59:00Z",
        }),
      ]),
    );

    const { unmount } = renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    expect(
      await screen.findByText(
        "Mercado cerrado: la orden queda pendiente y podrá ejecutarse cuando abra la rueda.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Precio servidor: \$ 6\.500,00/)).toBeInTheDocument();
    expect(screen.getByLabelText("Cotización desactualizada")).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("checkbox")).toBeDisabled();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).not.toBeDisabled();
    unmount();

    mockedGetLiveMarketFeed.mockResolvedValueOnce(
      makeFeed([
        makeQuote({
          ticker: "GGAL",
          last_price: 6500,
          market_open: true,
          price_in_session: false,
          data_freshness: "LIVE",
          last_real_update_at: "2026-12-23T13:30:10Z",
        }),
      ]),
    );

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    expect(
      await screen.findByText(
        "Todavía no hay un precio de esta rueda para GGAL: la orden queda pendiente.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("checkbox")).toBeDisabled();
  });

  it("treats quote as missing when holding currency differs from quote currency", async () => {
    const mismatchPortfolio: Portfolio = {
      ...basePortfolio,
      holdings: [
        {
          id: 9,
          portfolio_id: basePortfolio.id,
          asset_ticker: "AAPL",
          quantity: 10,
          average_buy_price: 15,
          current_price: 16,
          price_unit: 1,
          asset: {
            ticker: "AAPL",
            name: "Apple CEDEAR",
            asset_type: "CEDEAR",
            currency: "USD",
            sector: "TECHNOLOGY",
            market: "BYMA",
            price_unit: 1,
          },
        },
      ],
    };
    mockedGetPortfolios.mockResolvedValueOnce([mismatchPortfolio]);
    mockedGetPortfolioById.mockResolvedValueOnce(mismatchPortfolio);
    mockedGetLiveMarketFeed.mockResolvedValueOnce(
      makeFeed([
        makeQuote({
          ticker: "AAPL",
          name: "Apple Inc. (CEDEAR)",
          asset_type: "CEDEAR",
          currency: "ARS",
          last_price: 15120,
          data_freshness: "LIVE",
          market_open: true,
          price_in_session: true,
        }),
      ]),
    );

    const user = userEvent.setup();
    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="AAPL"
        initialPortfolioId={mismatchPortfolio.id}
      />,
    );

    expect(await screen.findByText(/Precio servidor: Sin cotización real/)).toBeInTheDocument();
    // The peso price must not be listed as if it were dollars either
    expect(screen.getByRole("option", { name: /^AAPL/ })).toHaveTextContent("Sin cotización real");
    expect(
      screen.getByText(
        "Orden a mercado bloqueada: AAPL no tiene cotización real vigente en el servidor.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "LÍMITE" }));
    expect(screen.getByRole("checkbox")).not.toBeChecked();
    expect(screen.getByRole("checkbox")).toBeDisabled();
  });

  it("does not re-create the order when /execute fails after creation", async () => {
    const user = userEvent.setup();
    const created: OrderRecord = {
      ...executedOrder("BUY"),
      id: "ord-created-99",
      status: "CREATED",
    };
    mockedCreateOrder.mockResolvedValueOnce(created);
    mockedExecuteOrder.mockRejectedValueOnce({
      response: { data: { error: { message: "Saldo insuficiente al liquidar" } } },
    });

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);

    expect(await screen.findByText(/Saldo insuficiente al liquidar/)).toBeInTheDocument();
    expect(mockedCreateOrder).toHaveBeenCalledTimes(1);
    expect(mockedExecuteOrder).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it("keeps the created-order guard when the portfolio list refreshes", async () => {
    const user = userEvent.setup();
    mockedGetPortfolios
      .mockReset()
      .mockResolvedValueOnce([basePortfolio])
      .mockResolvedValue([{ ...basePortfolio, total_market_value_ars: "2032501.00" }]);
    mockedCreateOrder.mockResolvedValue({ ...executedOrder("BUY"), status: "CREATED" });
    mockedExecuteOrder.mockRejectedValue({
      response: { data: { error: { message: "Saldo insuficiente al liquidar" } } },
    });

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );
    await user.click(await screen.findByRole("button", { name: /Confirmar Compra/ }));
    await waitFor(() => expect(mockedGetPortfolios).toHaveBeenCalledTimes(2));
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(screen.getByText(/Saldo insuficiente al liquidar/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it("labels a stale but real quote as outdated while the market is open", async () => {
    mockedGetLiveMarketFeed.mockResolvedValue(makeFeed([makeQuote({ data_freshness: "STALE" })]));
    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );
    expect(await screen.findByLabelText("Cotización desactualizada")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it("does not report a pending order as traded or settled", async () => {
    const user = userEvent.setup();
    mockedGetLiveMarketFeed.mockResolvedValue(
      makeFeed([
        makeQuote({
          ticker: "GGAL",
          last_price: 6500,
          market_open: false,
          price_in_session: false,
        }),
      ]),
    );
    mockedCreateOrder.mockResolvedValueOnce({ ...executedOrder("BUY"), status: "CREATED" });

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );
    await user.click(await screen.findByRole("button", { name: /Confirmar Compra/ }));

    expect(await screen.findByText("Orden Registrada en la FSM")).toBeInTheDocument();
    expect(mockedExecuteOrder).not.toHaveBeenCalled();
    expect(screen.getByText("Precio de Referencia:")).toBeInTheDocument();
    expect(screen.getByText("Total Estimado (ARS):")).toBeInTheDocument();
    expect(screen.queryByText(/Precio Operado|Total Liquidado/)).not.toBeInTheDocument();
  });

  it("switches to SELL and executes a SELL order", async () => {
    const user = userEvent.setup();
    const order = executedOrder("SELL");
    mockedCreateOrder.mockResolvedValueOnce({ ...order, status: "CREATED" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(screen.getByRole("button", { name: /VENTA \(ARS\)/ }));
    const qtyInput = screen.getByLabelText("Cantidad (Nominal):");
    await user.clear(qtyInput);
    expect(qtyInput).toHaveValue(null);
    expect(screen.getByRole("button", { name: /Confirmar Venta/ })).toBeDisabled();

    await user.type(qtyInput, "2");
    await user.click(screen.getByRole("button", { name: /Confirmar Venta/ }));

    await waitFor(() => {
      expect(mockedCreateOrder).toHaveBeenCalledWith(
        expect.objectContaining({
          side: "SELL",
          quantity: 2,
          price: null,
        }),
      );
    });
    expect(await screen.findByText("Orden Ejecutada y Liquidada en Cartera")).toBeInTheDocument();
  });

  it("blocks BUY submission when cash balance is insufficient", async () => {
    const lowCashPortfolio: Portfolio = {
      ...basePortfolio,
      cash_balance_ars: 1000,
    };
    mockedGetPortfolios.mockResolvedValueOnce([lowCashPortfolio]);
    mockedGetPortfolioById.mockResolvedValueOnce(lowCashPortfolio);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={lowCashPortfolio.id}
      />,
    );

    expect(await screen.findByText(/Saldo de caja en ARS insuficiente/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/Saldo de caja en ARS insuficiente/);
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it("blocks SELL submission when holdings are insufficient", async () => {
    const user = userEvent.setup();

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(screen.getByRole("button", { name: /VENTA \(ARS\)/ }));

    expect(
      await screen.findByText(/Tenencias insuficientes en cartera: posee 5 títulos de GGAL/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Venta/ })).toBeDisabled();
  });

  it("shows API error message when order creation fails", async () => {
    const user = userEvent.setup();
    mockedCreateOrder.mockRejectedValueOnce({
      response: { data: { detail: "Mercado cerrado para esta especie" } },
    });

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);

    expect(await screen.findByText("Mercado cerrado para esta especie")).toBeInTheDocument();
  });

  it("blocks MARKET when feed comes from CACHE_FALLBACK", async () => {
    mockedGetLiveMarketFeed.mockResolvedValueOnce(
      makeFeed([makeQuote({ ticker: "GGAL", last_price: 6500, data_freshness: "LIVE" })], {
        data_source: "CACHE_FALLBACK",
      }),
    );

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );

    expect(await screen.findByText(/Precio servidor: Sin cotización real/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it.each(["", "0", "-3", "2.5"])(
    "cannot submit quantity '%s', not even with Enter",
    async (value) => {
      const user = userEvent.setup();
      renderWithProviders(
        <OrderExecutionModal
          isOpen
          onClose={vi.fn()}
          initialTicker="GGAL"
          initialPortfolioId={basePortfolio.id}
        />,
      );
      const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
      const qtyInput = screen.getByLabelText("Cantidad (Nominal):");

      await user.clear(qtyInput);
      if (value) await user.type(qtyInput, value);
      await user.type(qtyInput, "{Enter}");

      expect(submitBtn).toBeDisabled();
      expect(mockedCreateOrder).not.toHaveBeenCalled();
    },
  );

  it("Criterion 2: marks cached quote STALE and blocks MARKET order when backend goes down", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    queryClient.setQueryData(
      marketKeys.quotes("ALL"),
      makeFeed([makeQuote({ ticker: "GGAL", last_price: 5600, data_freshness: "LIVE" })]),
    );
    mockedGetLiveMarketFeed.mockResolvedValueOnce(
      makeFeed([], {
        data_source: "CACHE_FALLBACK",
        ccl_rate: null,
        mep_rate: null,
        data_freshness: "STALE",
        fx_data_freshness: "STALE",
        last_real_update_at: null,
        fx_last_real_update_at: null,
      }),
    );

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
      { queryClient },
    );

    expect(
      await screen.findByText(
        "Orden a mercado bloqueada: GGAL no tiene cotización real vigente en el servidor.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Cotización desactualizada")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
    const updatedFeed = queryClient.getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"));
    expect(updatedFeed?.data_freshness).toBe("STALE");
    expect(updatedFeed?.quotes[0]?.data_freshness).toBe("STALE");
  });

  it("Criterion 2: blocks MARKET order when the backend goes down with the market closed", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    queryClient.setQueryData(
      marketKeys.quotes("ALL"),
      makeFeed([
        makeQuote({
          ticker: "GGAL",
          last_price: 5600,
          market_open: false,
          price_in_session: false,
          data_freshness: "STALE",
          last_real_update_at: "2026-12-22T20:59:00Z",
        }),
      ]),
    );
    mockedGetLiveMarketFeed.mockRejectedValueOnce(new Error("offline"));

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
      { queryClient },
    );

    expect(
      await screen.findByText(
        "Orden a mercado bloqueada: GGAL no tiene cotización real vigente en el servidor.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Confirmar Compra/ })).toBeDisabled();
  });

  it("Criterion 7: reuses idempotency_key on createOrder retry, invalidates orderKeys.all on error, and rotates on change or after success", async () => {
    const user = userEvent.setup();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const order = executedOrder("BUY");
    mockedCreateOrder
      .mockRejectedValueOnce(new Error("Network error"))
      .mockResolvedValueOnce({ ...order, status: "CREATED" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    const { unmount } = renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
      { queryClient },
    );

    const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);
    expect(
      await screen.findByText(/Error al despachar la orden a BYMA|Network error/),
    ).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: orderKeys.all });

    // Retry without changing fields -> same idempotency_key
    await user.click(screen.getByRole("button", { name: /Confirmar Compra/ }));
    await waitFor(() => expect(mockedCreateOrder).toHaveBeenCalledTimes(2));

    const firstKey = mockedCreateOrder.mock.calls[0]?.[0].idempotency_key;
    const retryKey = mockedCreateOrder.mock.calls[1]?.[0].idempotency_key;
    expect(firstKey).toBeTruthy();
    expect(retryKey).toBe(firstKey);
    expect(await screen.findByText("Orden Ejecutada y Liquidada en Cartera")).toBeInTheDocument();
    unmount();

    // Change a field after a failed attempt -> different idempotency_key
    mockedCreateOrder
      .mockRejectedValueOnce(new Error("Timeout"))
      .mockResolvedValueOnce({ ...order, status: "CREATED" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPortfolioId={basePortfolio.id}
      />,
    );
    await user.click(await screen.findByRole("button", { name: /Confirmar Compra/ }));
    expect(await screen.findByText(/Timeout|Error al despachar/)).toBeInTheDocument();

    const qtyInput = screen.getByLabelText("Cantidad (Nominal):");
    await user.clear(qtyInput);
    await user.type(qtyInput, "5");
    await user.click(screen.getByRole("button", { name: /Confirmar Compra/ }));
    await waitFor(() => expect(mockedCreateOrder).toHaveBeenCalledTimes(4));

    const thirdKey = mockedCreateOrder.mock.calls[2]?.[0].idempotency_key;
    const changedFieldKey = mockedCreateOrder.mock.calls[3]?.[0].idempotency_key;
    expect(thirdKey).toBeTruthy();
    expect(changedFieldKey).toBeTruthy();
    expect(changedFieldKey).not.toBe(thirdKey);
    expect(thirdKey).not.toBe(firstKey);
  });
});
