import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OrderExecutionModal } from "@/components/orders/OrderExecutionModal";
import { orderService } from "@/services/orderService";
import { portfolioService } from "@/services/portfolioService";
import { renderWithProviders } from "@/test/render";
import type { OrderRecord, Portfolio } from "@/types/api";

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

const mockedGetPortfolios = vi.mocked(portfolioService.getPortfolios);
const mockedGetPortfolioById = vi.mocked(portfolioService.getPortfolioById);
const mockedCreateOrder = vi.mocked(orderService.createOrder);
const mockedExecuteOrder = vi.mocked(orderService.executeOrder);

const basePortfolio: Portfolio = {
  id: "pf-order-001",
  user_id: "user-test-001",
  name: "Cartera Operativa",
  investor_profile: "MODERATE",
  cash_balance_ars: 100000,
  cash_balance_usd: 1000,
  holdings: [
    {
      id: 1,
      portfolio_id: "pf-order-001",
      asset_ticker: "GGAL",
      quantity: 5,
      average_buy_price: 4500,
      current_price: 5000,
      asset: {
        ticker: "GGAL",
        name: "Galicia",
        asset_type: "STOCK",
        currency: "ARS",
        sector: "FINANCIALS",
        market: "BYMA",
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
  quantity: side === "BUY" ? 10 : 2,
  price: 1000,
  gross_amount: side === "BUY" ? 10000 : 2000,
  total_fees: side === "BUY" ? 70.5 : 14.1,
  net_amount: side === "BUY" ? 10070.5 : 1985.9,
  status: "EXECUTED",
  created_at: "2026-12-20T15:00:00Z",
});

describe("OrderExecutionModal", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    mockedGetPortfolios.mockResolvedValue([basePortfolio]);
    mockedGetPortfolioById.mockResolvedValue(basePortfolio);
  });

  it("creates and executes a BUY order with expected payload", async () => {
    const user = userEvent.setup();
    const order = executedOrder("BUY");
    mockedCreateOrder.mockResolvedValueOnce({ ...order, status: "PENDING" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPrice={1000}
        initialPortfolioId={basePortfolio.id}
      />,
    );

    const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);

    await waitFor(() => {
      expect(mockedCreateOrder).toHaveBeenCalledWith(
        expect.objectContaining({
          portfolio_id: basePortfolio.id,
          ticker: "GGAL",
          side: "BUY",
          order_type: "MARKET",
          quantity: 10,
          currency: "ARS",
        }),
      );
    });
    expect(mockedExecuteOrder).toHaveBeenCalledWith(order.id);
    expect(await screen.findByText("Orden Ejecutada y Liquidada en Cartera")).toBeInTheDocument();
  });

  it("switches to SELL and executes a SELL order", async () => {
    const user = userEvent.setup();
    const order = executedOrder("SELL");
    mockedCreateOrder.mockResolvedValueOnce({ ...order, status: "PENDING" });
    mockedExecuteOrder.mockResolvedValueOnce(order);

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPrice={1000}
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
    expect(qtyInput).toHaveValue(2);

    await user.click(screen.getByRole("button", { name: /Confirmar Venta/ }));

    await waitFor(() => {
      expect(mockedCreateOrder).toHaveBeenCalledWith(
        expect.objectContaining({
          side: "SELL",
          quantity: 2,
        }),
      );
    });
    expect(await screen.findByText("Orden Ejecutada y Liquidada en Cartera")).toBeInTheDocument();
  });

  it("computes the 0.705% commission breakdown (0.50% + 21% VAT + 0.10%)", async () => {
    const user = userEvent.setup();

    renderWithProviders(
      <OrderExecutionModal
        isOpen
        onClose={vi.fn()}
        initialTicker="GGAL"
        initialPrice={1000}
        initialPortfolioId={basePortfolio.id}
      />,
    );

    await screen.findByText("Cómputo Pre-Trade de Comisiones (ARS)");
    await user.click(screen.getByRole("button", { name: "LÍMITE" }));
    const priceInput = screen.getByLabelText(/Precio Límite/);
    await user.clear(priceInput);
    await user.type(priceInput, "1000");

    // Gross = 10 * 1000 = 10,000.00; broker = 50.00; VAT = 10.50; market = 10.00; net BUY = 10,070.50
    expect(screen.getByText("$ 10.000,00")).toBeInTheDocument();
    expect(screen.getByText("$ 50,00")).toBeInTheDocument();
    expect(screen.getByText("$ 10,50")).toBeInTheDocument();
    expect(screen.getByText("$ 10,00")).toBeInTheDocument();
    expect(screen.getByText("$ 10.070,50")).toBeInTheDocument();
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
        initialPrice={1000}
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
        initialPrice={1000}
        initialPortfolioId={basePortfolio.id}
      />,
    );

    await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(screen.getByRole("button", { name: /VENTA \(ARS\)/ }));

    expect(
      await screen.findByText(/Tenencias insuficientes en cartera: posee 5 títulos de GGAL/),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/Tenencias insuficientes en cartera/);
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
        initialPrice={1000}
        initialPortfolioId={basePortfolio.id}
      />,
    );

    const submitBtn = await screen.findByRole("button", { name: /Confirmar Compra/ });
    await user.click(submitBtn);

    expect(await screen.findByText("Mercado cerrado para esta especie")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Mercado cerrado para esta especie");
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
          initialPrice={1000}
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
});
