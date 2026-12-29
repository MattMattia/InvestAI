import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QuotesTable } from "@/components/market/QuotesTable";
import type { CedearOvernightGap, MarketQuote } from "@/types/api";

function makeGap(overrides: Partial<CedearOvernightGap> = {}): CedearOvernightGap {
  return {
    ticker: "SPY",
    underlying_ticker: "SPY",
    ratio: 60,
    theoretical_price_ars: 21606.08,
    gap_nominal_ars: -73.92,
    gap_pct: -0.34,
    byma_close_ars: 21680,
    byma_close_at: "2026-12-26T21:00:00Z", // 2026-12-26 18:00 ART
    us_price_usd: 740.23,
    us_price_at: "2026-12-27T00:55:00Z", // 2026-12-26 19:55 ET
    us_price_session: "POST_MARKET",
    us_current_session: "POST_MARKET",
    ccl_rate: 1751.3,
    ccl_observed_at: "2026-12-27T00:58:00Z",
    ccl_source: "DOLARAPI_CCL",
    overnight_source_available: true,
    gap_reason: null,
    informational_only: true,
    ...overrides,
  };
}

function makeQuote(overrides: Partial<MarketQuote> = {}): MarketQuote {
  return {
    ticker: "SPY",
    name: "SPDR S&P 500 ETF Trust (CEDEAR 60:1)",
    asset_type: "CEDEAR",
    currency: "ARS",
    market_calendar: "BYMA_EQUITY",
    session_state: "CLOSED",
    market_open: false,
    last_price: 21680,
    open_price: 21500,
    high_price: 21750,
    low_price: 21450,
    previous_close: 21500,
    change_pct: 0.84,
    change_nominal: 180,
    volume_shares: 410400,
    volume_amount: 8897472000,
    updated_at: "2026-12-26T21:25:00Z",
    data_source: "YAHOO_LIVE",
    data_freshness: "LIVE",
    last_real_update_at: "2026-12-26T21:25:00Z",
    ...overrides,
  };
}

describe("QuotesTable (L-09 Spec 03 §2.2 & §2.3)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // 2026-12-27T01:30:00Z -> 2026-12-26 22:30 ART
    vi.setSystemTime(new Date("2026-12-27T01:30:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders Brecha Proy. header with visible informational subtitle and colSpan=9 on empty/loading", () => {
    const { rerender } = render(
      <QuotesTable quotes={[]} selectedTicker="SPY" onSelectTicker={vi.fn()} isLoading={true} />,
    );

    const header = screen.getByRole("columnheader", { name: /Brecha Proy\./i });
    expect(header).toHaveTextContent("Informativa · fuera de rueda BYMA");
    expect(screen.getByText(/Cargando cotizaciones/).closest("td")).toHaveAttribute("colspan", "9");

    rerender(
      <QuotesTable quotes={[]} selectedTicker="SPY" onSelectTicker={vi.fn()} isLoading={false} />,
    );
    expect(screen.getByText(/No se encontraron especies/).closest("td")).toHaveAttribute(
      "colspan",
      "9",
    );
  });

  it("Criterion 1: renders negative, positive, and zero CEDEAR overnight gaps with non-color cues and ART close date", () => {
    const quotes: MarketQuote[] = [
      makeQuote({
        ticker: "SPY",
        overnight_gap: makeGap(),
      }),
      makeQuote({
        ticker: "NVDA",
        name: "NVIDIA CEDEAR",
        last_price: 10370,
        overnight_gap: makeGap({
          ticker: "NVDA",
          theoretical_price_ars: 10561.85,
          gap_pct: 1.85,
          gap_nominal_ars: 191.85,
          byma_close_ars: 10370,
          byma_close_at: "2026-12-24T18:00:00Z", // 24/12 ART (not today)
          us_price_at: "2026-12-26T20:15:00Z", // 15:15 ET
          us_price_session: "CORE",
        }),
      }),
      makeQuote({
        ticker: "KO",
        name: "Coca-Cola CEDEAR",
        last_price: 16470,
        overnight_gap: makeGap({
          ticker: "KO",
          theoretical_price_ars: 16470,
          gap_pct: 0,
          gap_nominal_ars: 0,
          byma_close_ars: 16470,
        }),
      }),
    ];

    render(
      <QuotesTable
        quotes={quotes}
        selectedTicker="SPY"
        onSelectTicker={vi.fn()}
        isMarketOpen={false}
        dataFreshness="LIVE"
      />,
    );

    const spyRow = screen.getByRole("button", { name: "SPY" }).closest("tr") as HTMLTableRowElement;
    expect(within(spyRow).getByText("-0.34%")).toBeInTheDocument();
    expect(within(spyRow).getByText("Brecha negativa")).toBeInTheDocument();
    expect(within(spyRow).getByText(/Teór\.\s+\$ 21\.606,08/)).toBeInTheDocument();
    expect(within(spyRow).getByText(/Cierre \$ 21\.680,00/)).toBeInTheDocument();
    expect(within(spyRow).getByText(/Post 19:55 ET/)).toBeInTheDocument();
    expect(within(spyRow).getByText("Cerrado")).toBeInTheDocument();
    // Same ART date (26/12) -> must NOT append (26/12)
    expect(spyRow.textContent).not.toContain("26/12");

    const nvdaRow = screen
      .getByRole("button", { name: "NVDA" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(nvdaRow).getByText("+1.85%")).toBeInTheDocument();
    expect(within(nvdaRow).getByText("Brecha positiva")).toBeInTheDocument();
    expect(within(nvdaRow).getByText(/Teór\.\s+\$ 10\.561,85/)).toBeInTheDocument();
    expect(within(nvdaRow).getByText(/Cierre \$ 10\.370,00 \(24\/12\)/)).toBeInTheDocument();
    expect(within(nvdaRow).getByText(/Rueda US 15:15 ET/)).toBeInTheDocument();

    const koRow = screen.getByRole("button", { name: "KO" }).closest("tr") as HTMLTableRowElement;
    expect(within(koRow).getByText("0.00%")).toBeInTheDocument();
    expect(within(koRow).getByText("Brecha neutra")).toBeInTheDocument();
  });

  it("Criterion 2: shows overnight no-feed notice and US closed notice when overnight_source_available is false", () => {
    const quotes: MarketQuote[] = [
      makeQuote({
        ticker: "SPY",
        overnight_gap: makeGap({
          overnight_source_available: false,
          us_price_session: "POST_MARKET",
          us_current_session: "OVERNIGHT",
        }),
      }),
      makeQuote({
        ticker: "AAPL",
        name: "Apple CEDEAR",
        overnight_gap: makeGap({
          ticker: "AAPL",
          overnight_source_available: false,
          us_price_session: "POST_MARKET",
          us_current_session: "CLOSED",
        }),
      }),
    ];

    render(
      <QuotesTable
        quotes={quotes}
        selectedTicker="SPY"
        onSelectTicker={vi.fn()}
        isMarketOpen={false}
        dataFreshness="LIVE"
      />,
    );

    const spyRow = screen.getByRole("button", { name: "SPY" }).closest("tr") as HTMLTableRowElement;
    expect(within(spyRow).getByText("-0.34%")).toBeInTheDocument();
    expect(within(spyRow).getByText("Sin feed nocturno (20–04 ET)")).toBeInTheDocument();

    const aaplRow = screen
      .getByRole("button", { name: "AAPL" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(aaplRow).getByText("-0.34%")).toBeInTheDocument();
    expect(within(aaplRow).getByText("EE.UU. cerrado")).toBeInTheDocument();
  });

  it("Criteria 3 & 4: renders explicit gap reasons, En rueda when BYMA is open, and generic fallback for unknown reason", () => {
    const quotes: MarketQuote[] = [
      makeQuote({
        ticker: "SPY",
        overnight_gap: makeGap({
          gap_pct: null,
          theoretical_price_ars: null,
          gap_nominal_ars: null,
          gap_reason: "US_PRICE_NOT_AFTER_BYMA_CLOSE",
        }),
      }),
      makeQuote({
        ticker: "XYZ",
        name: "CEDEAR Sin Ratio",
        overnight_gap: makeGap({
          ticker: "XYZ",
          gap_pct: null,
          theoretical_price_ars: null,
          gap_nominal_ars: null,
          gap_reason: "UNCONFIRMED_RATIO",
        }),
      }),
      makeQuote({
        ticker: "AAPL",
        name: "Apple CEDEAR",
        session_state: "CORE",
        market_open: true,
        overnight_gap: makeGap({
          ticker: "AAPL",
          gap_pct: null,
          theoretical_price_ars: null,
          gap_nominal_ars: null,
          gap_reason: "BYMA_MARKET_OPEN",
        }),
      }),
      makeQuote({
        ticker: "MELI",
        name: "MercadoLibre CEDEAR",
        overnight_gap: makeGap({
          ticker: "MELI",
          gap_pct: null,
          theoretical_price_ars: null,
          gap_nominal_ars: null,
          gap_reason: "FUTURE_UNKNOWN_REASON",
        }),
      }),
    ];

    render(
      <QuotesTable
        quotes={quotes}
        selectedTicker="SPY"
        onSelectTicker={vi.fn()}
        isMarketOpen={false}
        dataFreshness="LIVE"
      />,
    );

    const spyRow = screen.getByRole("button", { name: "SPY" }).closest("tr") as HTMLTableRowElement;
    expect(within(spyRow).getByText("Sin precio US post-cierre")).toBeInTheDocument();

    const xyzRow = screen.getByRole("button", { name: "XYZ" }).closest("tr") as HTMLTableRowElement;
    expect(within(xyzRow).getByText("Ratio sin confirmar")).toBeInTheDocument();

    const aaplRow = screen
      .getByRole("button", { name: "AAPL" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(aaplRow).getByText("En rueda")).toBeInTheDocument();

    const meliRow = screen
      .getByRole("button", { name: "MELI" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(meliRow).getByText("Brecha no disponible")).toBeInTheDocument();
  });

  it("Criterion 6: hides any stale or degraded CEDEAR gap and renders Sin datos vigentes", () => {
    const quoteWithOldGap = makeQuote({
      ticker: "SPY",
      overnight_gap: makeGap(),
    });

    for (const props of [
      { isDegraded: true, dataFreshness: "LIVE" as const },
      { isDegraded: false, dataFreshness: "STALE" as const },
    ]) {
      const { unmount } = render(
        <QuotesTable
          quotes={[quoteWithOldGap]}
          selectedTicker="SPY"
          onSelectTicker={vi.fn()}
          isMarketOpen={false}
          {...props}
        />,
      );

      expect(screen.getByText("Sin datos vigentes")).toBeInTheDocument();
      expect(screen.queryByText("-0.34%")).not.toBeInTheDocument();
      expect(screen.queryByText(/21\.606,08/)).not.toBeInTheDocument();
      unmount();
    }
  });

  it("Criterion 7 & non-CEDEARs: renders Sin precio real (not Cerrado) for AL30 and sr-only No aplica for stock/bond", () => {
    const quotes: MarketQuote[] = [
      makeQuote({
        ticker: "AL30",
        name: "Bono AL30",
        asset_type: "BOND",
        session_state: "CLOSED",
        data_source: "CACHE_FALLBACK",
        data_freshness: "STALE",
        last_real_update_at: null,
        overnight_gap: undefined,
      }),
      makeQuote({
        ticker: "GGAL",
        name: "Grupo Financiero Galicia",
        asset_type: "STOCK",
        session_state: "CLOSED",
        data_source: "YAHOO_LIVE",
        data_freshness: "DELAYED",
        last_real_update_at: "2026-12-26T21:25:00Z",
        overnight_gap: undefined,
      }),
    ];

    render(
      <QuotesTable
        quotes={quotes}
        selectedTicker="GGAL"
        onSelectTicker={vi.fn()}
        isMarketOpen={false}
        dataFreshness="DELAYED"
      />,
    );

    const al30Row = screen
      .getByRole("button", { name: "AL30" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(al30Row).getByText("Sin precio real")).toBeInTheDocument();
    expect(within(al30Row).queryByText("Cerrado")).not.toBeInTheDocument();
    expect(within(al30Row).getByText("No aplica")).toBeInTheDocument();

    const ggalRow = screen
      .getByRole("button", { name: "GGAL" })
      .closest("tr") as HTMLTableRowElement;
    expect(within(ggalRow).getByText("Cerrado")).toBeInTheDocument();
    expect(within(ggalRow).queryByText("Demorado")).not.toBeInTheDocument();
    expect(within(ggalRow).getByText("No aplica")).toBeInTheDocument();
  });

  it("Operar passes last_price (never theoretical_price_ars) and all buttons have explicit type=button", async () => {
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const onTrade = vi.fn();
    const spyQuote = makeQuote({
      ticker: "SPY",
      last_price: 21680,
      overnight_gap: makeGap({ theoretical_price_ars: 21606.08 }),
    });

    const { container } = render(
      <QuotesTable
        quotes={[spyQuote]}
        selectedTicker="SPY"
        onSelectTicker={vi.fn()}
        onTradeTicker={onTrade}
        isMarketOpen={false}
        dataFreshness="LIVE"
      />,
    );

    const buttons = container.querySelectorAll("button");
    expect(buttons.length).toBeGreaterThanOrEqual(2);
    for (const btn of buttons) {
      expect(btn).toHaveAttribute("type", "button");
    }

    await user.click(screen.getByRole("button", { name: "Operar" }));
    expect(onTrade).toHaveBeenCalledTimes(1);
    const passedQuote = onTrade.mock.calls[0]?.[0] as MarketQuote;
    expect(passedQuote.last_price).toBe(21680);
    expect(passedQuote.last_price).not.toBe(21606.08);
  });
});
