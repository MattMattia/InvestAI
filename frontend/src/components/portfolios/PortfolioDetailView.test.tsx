import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PortfolioDetailView } from "@/components/portfolios/PortfolioDetailView";
import { ApiError } from "@/lib/apiClient";
import { portfolioService } from "@/services/portfolioService";
import { renderWithProviders } from "@/test/render";
import type { Portfolio } from "@/types/api";

vi.mock("@/services/portfolioService", () => ({
  portfolioService: {
    getPortfolioById: vi.fn(),
    updatePortfolio: vi.fn(),
    applyCashMovement: vi.fn(),
    deletePortfolio: vi.fn(),
  },
}));

vi.mock("@/services/orderService", () => ({
  orderService: { getRecentOrders: vi.fn().mockResolvedValue([]) },
}));

const mockedGet = vi.mocked(portfolioService.getPortfolioById);
const mockedMove = vi.mocked(portfolioService.applyCashMovement);
const mockedUpdate = vi.mocked(portfolioService.updatePortfolio);

const portfolio: Portfolio = {
  id: "pf-cash-001",
  user_id: "user-test-001",
  name: "Cartera Caja",
  investor_profile: "MODERATE",
  cash_balance_ars: "1000.00",
  cash_balance_usd: "50.00",
  holdings: [],
};

async function openCashForm() {
  const user = userEvent.setup();
  renderWithProviders(<PortfolioDetailView portfolioId={portfolio.id} />);
  await user.click(await screen.findByRole("button", { name: "Depositar / Caja" }));
  const amount = await screen.findByLabelText(/Monto a/);
  return { user, amount, submit: screen.getByRole("button", { name: /Aplicar Movimiento/ }) };
}

const sentKeys = () => mockedMove.mock.calls.map(([, , key]) => key);

describe("PortfolioDetailView cash movements", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockedGet.mockResolvedValue(portfolio);
    mockedMove.mockResolvedValue({ ...portfolio, cash_balance_ars: "1250.50" });
  });

  it("sends the movement instead of absolute balances", async () => {
    const { amount, submit } = await openCashForm();
    // A new balance changes the portfolio object, which must not hide the confirmation.
    mockedGet.mockResolvedValue({ ...portfolio, cash_balance_ars: "1250.50" });
    fireEvent.change(amount, { target: { value: "250.5" } });
    fireEvent.click(submit);

    expect(await screen.findByText(/acreditado exitosamente/)).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.getByText(/acreditado exitosamente/)).toBeInTheDocument();
    expect(mockedMove).toHaveBeenCalledWith(
      portfolio.id,
      { currency: "ARS", direction: "DEPOSIT", amount: "250.50" },
      expect.any(String),
    );
    expect(mockedUpdate).not.toHaveBeenCalled();
  });

  it("lets the server decide a withdrawal above the balance on screen", async () => {
    mockedMove.mockRejectedValueOnce(
      new ApiError("Fondos insuficientes: requerido 5000.00, disponible 1000.00.", 409),
    );
    const { user, amount, submit } = await openCashForm();
    await user.click(screen.getByRole("button", { name: "- Retirar" }));
    fireEvent.change(amount, { target: { value: "5000" } });
    fireEvent.click(submit);

    expect(await screen.findByText(/disponible 1000.00/)).toBeInTheDocument();
    expect(mockedMove.mock.calls[0]?.[1]).toEqual({
      currency: "ARS",
      direction: "WITHDRAW",
      amount: "5000.00",
    });
  });

  it("reuses the key when the same movement is retried after a failure", async () => {
    mockedMove.mockRejectedValueOnce(new ApiError("timeout of 15000ms exceeded", 0));
    const { submit } = await openCashForm();

    fireEvent.click(submit);
    await screen.findByText(/timeout/);
    fireEvent.click(submit);
    await screen.findByText(/acreditado exitosamente/);

    const [first, retry] = sentKeys();
    expect(first).toBeTruthy();
    expect(retry).toBe(first);
  });

  it("uses a new key after a success and when the movement changes", async () => {
    const { amount, submit } = await openCashForm();
    fireEvent.click(submit);
    await screen.findByText(/acreditado exitosamente/);

    mockedMove.mockRejectedValueOnce(new ApiError("Network Error", 0));
    fireEvent.click(submit);
    await screen.findByText("Network Error");
    fireEvent.change(amount, { target: { value: "7" } });
    fireEvent.click(submit);
    await waitFor(() => expect(mockedMove).toHaveBeenCalledTimes(3));

    expect(new Set(sentKeys()).size).toBe(3);
  });

  it("rejects an amount that rounds to zero", async () => {
    const { amount, submit } = await openCashForm();
    fireEvent.change(amount, { target: { value: "0.001" } });
    fireEvent.submit(submit.closest("form") as HTMLFormElement);

    expect(await screen.findByText(/estrictamente positivo/)).toBeInTheDocument();
    expect(mockedMove).not.toHaveBeenCalled();
  });
});
