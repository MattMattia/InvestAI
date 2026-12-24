import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { AssetAllocationDonut } from "@/components/portfolios/AssetAllocationDonut";
import type { Portfolio } from "@/types/api";

const makePortfolio = (overrides: Partial<Portfolio> = {}): Portfolio => ({
  id: "pf-test-001",
  user_id: "user-test-001",
  name: "Cartera Test",
  investor_profile: "MODERATE",
  cash_balance_ars: 0,
  cash_balance_usd: 0,
  holdings: [],
  ...overrides,
});

describe("AssetAllocationDonut", () => {
  it("renders empty state when portfolio has no cash or holdings", () => {
    render(<AssetAllocationDonut portfolio={makePortfolio()} />);

    expect(screen.getByText("Sin Posiciones")).toBeInTheDocument();
    expect(
      screen.getByText("No hay tenencias ni saldo en ARS para este portafolio."),
    ).toBeInTheDocument();
  });

  it("renders a full circle for a 100% cash portfolio", () => {
    const { container } = render(
      <AssetAllocationDonut portfolio={makePortfolio({ cash_balance_ars: 150000 })} />,
    );

    expect(screen.getByText("Caja ARS")).toBeInTheDocument();
    expect(screen.getByText("100.0%")).toBeInTheDocument();
    expect(screen.getByText("1 posición")).toBeInTheDocument();
    const cashCircle = container.querySelector('circle[pointer-events="stroke"]');
    expect(cashCircle).toBeInTheDocument();
    expect(container.querySelectorAll('path[pointer-events="stroke"]')).toHaveLength(0);
  });

  it("renders sectors for cash and holdings with accurate weights", () => {
    const portfolio = makePortfolio({
      cash_balance_ars: 25000,
      holdings: [
        {
          id: 1,
          portfolio_id: "pf-test-001",
          asset_ticker: "GGAL",
          quantity: 10,
          average_buy_price: 4000,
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
        {
          id: 2,
          portfolio_id: "pf-test-001",
          asset_ticker: "PAMP",
          quantity: 10,
          average_buy_price: 2000,
          current_price: 2500,
          asset: {
            ticker: "PAMP",
            name: "Pampa",
            asset_type: "STOCK",
            currency: "ARS",
            sector: "ENERGY",
            market: "BYMA",
          },
        },
      ],
    });

    const { container } = render(<AssetAllocationDonut portfolio={portfolio} />);

    expect(screen.getByText("Caja ARS")).toBeInTheDocument();
    expect(screen.getByText("GGAL")).toBeInTheDocument();
    expect(screen.getByText("PAMP")).toBeInTheDocument();
    expect(screen.getByText("50.0%")).toBeInTheDocument();
    expect(screen.getAllByText("25.0%")).toHaveLength(2);
    expect(screen.getByText("3 posiciones")).toBeInTheDocument();
    expect(container.querySelectorAll('path[pointer-events="stroke"]')).toHaveLength(3);
  });

  it("toggles between ARS and USD views", async () => {
    const user = userEvent.setup();
    const portfolio = makePortfolio({
      cash_balance_ars: 100000,
      cash_balance_usd: 500,
    });

    render(<AssetAllocationDonut portfolio={portfolio} />);

    expect(screen.getByText("Asignación por Activo (ARS)")).toBeInTheDocument();
    expect(screen.getByText("Caja ARS")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "USD" }));

    expect(screen.getByText("Asignación por Activo (USD)")).toBeInTheDocument();
    expect(screen.getByText("Caja USD")).toBeInTheDocument();
    expect(screen.queryByText("Caja ARS")).not.toBeInTheDocument();
  });

  it("uses server currency and price_unit=100 market_value_native for AL30D in USD", async () => {
    const user = userEvent.setup();
    const portfolio = makePortfolio({
      cash_balance_usd: 200,
      holdings: [
        {
          id: 1,
          portfolio_id: "pf-test-001",
          asset_ticker: "GGAL",
          quantity: 10,
          average_buy_price: 6000,
          current_price: 6500,
          price_unit: 1,
          market_value_native: "65000.00",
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
        {
          id: 2,
          portfolio_id: "pf-test-001",
          asset_ticker: "AL30D",
          quantity: 1000,
          average_buy_price: 65,
          current_price: 68.45,
          price_unit: 100,
          market_value_native: "684.50",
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
    });

    render(<AssetAllocationDonut portfolio={portfolio} />);

    expect(screen.getByText("GGAL")).toBeInTheDocument();
    expect(screen.queryByText("AL30D")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "USD" }));

    expect(screen.getByText("AL30D")).toBeInTheDocument();
    expect(screen.getByText("US$ 684,50")).toBeInTheDocument();
    expect(screen.getByText("US$ 884,50")).toBeInTheDocument();
    expect(screen.queryByText("GGAL")).not.toBeInTheDocument();
  });

  it("shows hovered sector detail in the center on pointerenter", () => {
    const portfolio = makePortfolio({
      cash_balance_ars: 40000,
      holdings: [
        {
          id: 1,
          portfolio_id: "pf-test-001",
          asset_ticker: "YPFD",
          quantity: 2,
          average_buy_price: 25000,
          current_price: 30000,
          asset: {
            ticker: "YPFD",
            name: "YPF",
            asset_type: "STOCK",
            currency: "ARS",
            sector: "ENERGY",
            market: "BYMA",
          },
        },
      ],
    });

    render(<AssetAllocationDonut portfolio={portfolio} />);

    expect(screen.getByText("Total ARS")).toBeInTheDocument();
    fireEvent.pointerEnter(screen.getByText("YPFD"));

    expect(screen.queryByText("Total ARS")).not.toBeInTheDocument();
    expect(screen.getAllByText("YPFD").length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText("60.0%").length).toBeGreaterThanOrEqual(2);
  });

  it("clears hovered sector detail on pointerleave", () => {
    const portfolio = makePortfolio({
      cash_balance_ars: 100000,
    });

    render(<AssetAllocationDonut portfolio={portfolio} />);

    const legendItem = screen.getByText("Caja ARS");
    fireEvent.pointerEnter(legendItem);
    expect(screen.queryByText("Total ARS")).not.toBeInTheDocument();

    fireEvent.pointerLeave(legendItem);
    expect(screen.getByText("Total ARS")).toBeInTheDocument();
    expect(screen.getByText("1 posición")).toBeInTheDocument();
  });

  it("handles invalid numeric values without rendering NaN", () => {
    const portfolio = makePortfolio({
      cash_balance_ars: "not-a-number",
      cash_balance_usd: Number.POSITIVE_INFINITY,
      holdings: [
        {
          id: 1,
          portfolio_id: "pf-test-001",
          asset_ticker: "BMA",
          quantity: "NaN",
          average_buy_price: "bad",
          current_price: Number.NaN,
          asset: {
            ticker: "BMA",
            name: "Macro",
            asset_type: "STOCK",
            currency: "ARS",
            sector: "FINANCIALS",
            market: "BYMA",
          },
        },
      ],
    });

    const { container } = render(<AssetAllocationDonut portfolio={portfolio} />);

    expect(container.textContent).not.toContain("NaN");
    expect(container.textContent).not.toContain("Infinity");
    expect(screen.getByText("Sin Posiciones")).toBeInTheDocument();
  });
});
