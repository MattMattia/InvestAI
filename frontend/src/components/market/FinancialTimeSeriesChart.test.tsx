import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import {
  type ChartTimeframe,
  FinancialTimeSeriesChart,
} from "@/components/market/FinancialTimeSeriesChart";
import { formatMoney } from "@/lib/formatters";
import { CCL_REFERENCE_RATE } from "@/services/marketService";
import type { HistoricalBar, MarketQuote } from "@/types/api";

const makeQuote = (overrides: Partial<MarketQuote> = {}): MarketQuote => ({
  ticker: "GGAL",
  name: "Grupo Financiero Galicia S.A.",
  asset_type: "STOCK",
  currency: "ARS",
  last_price: 5200,
  change_pct: 4.0,
  change_nominal: 200,
  updated_at: "2026-12-20T15:00:00Z",
  ...overrides,
});

const SAMPLE_BARS: HistoricalBar[] = [
  {
    timestamp: "2026-12-18T14:00:00Z",
    open: 4950,
    high: 5050,
    low: 4900,
    close: 5000,
    volume: 100000,
  },
  {
    timestamp: "2026-12-19T14:00:00Z",
    open: 5000,
    high: 5150,
    low: 4980,
    close: 5100,
    volume: 120000,
  },
  {
    timestamp: "2026-12-20T14:00:00Z",
    open: 5100,
    high: 5250,
    low: 5080,
    close: 5200,
    volume: 150000,
  },
];

describe("FinancialTimeSeriesChart", () => {
  it("renders empty message when there are no bars", () => {
    render(
      <FinancialTimeSeriesChart
        bars={[]}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
      />,
    );

    expect(
      screen.getByText("No existen registros de cotizaciones históricas para GGAL."),
    ).toBeInTheDocument();
  });

  it("renders a single-point series without NaN or zero-division errors", () => {
    const { container } = render(
      <FinancialTimeSeriesChart
        bars={[SAMPLE_BARS[0]]}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
      />,
    );

    const svg = container.querySelector("svg");
    expect(svg).toBeInTheDocument();
    expect(svg?.innerHTML).not.toContain("NaN");
    expect(svg?.innerHTML).not.toContain("Infinity");
    expect(screen.getByText("0.00% (1M)")).toBeInTheDocument();
  });

  it("triggers onTimeframeChange with mapped timeframe ids for 1D, 1S, 1M and 1A", async () => {
    const user = userEvent.setup();
    const onTimeframeChange = vi.fn<(tf: ChartTimeframe) => void>();

    render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={onTimeframeChange}
        quote={makeQuote()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "1D" }));
    await user.click(screen.getByRole("button", { name: "1S" }));
    await user.click(screen.getByRole("button", { name: "1M" }));
    await user.click(screen.getByRole("button", { name: "1A" }));

    expect(onTimeframeChange.mock.calls.map((call) => call[0])).toEqual(["1D", "1W", "1M", "1Y"]);
  });

  it("converts prices to USD using a valid cclRate", async () => {
    const user = userEvent.setup();
    render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
        cclRate={1000}
      />,
    );

    await user.click(screen.getByRole("button", { name: "USD (CCL)" }));

    expect(screen.getByText("US$ 5,20")).toBeInTheDocument();
    expect(screen.getByText(/TC CCL Ref:.*1\.000.*ARS\/USD/)).toBeInTheDocument();
  });

  it("falls back to CCL_REFERENCE_RATE when cclRate is invalid or missing", async () => {
    const user = userEvent.setup();
    render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
        cclRate={0}
      />,
    );

    await user.click(screen.getByRole("button", { name: "USD (CCL)" }));

    const expectedUsd = (5200 / CCL_REFERENCE_RATE).toFixed(2).replace(".", ",");
    expect(screen.getByText(`US$ ${expectedUsd}`)).toBeInTheDocument();
    expect(screen.getByText(/TC CCL Ref:.*1\.668,8.*ARS\/USD/)).toBeInTheDocument();
  });

  it("shows crosshair tooltip on mouseMove and hides it on mouseLeave", () => {
    const { container } = render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
      />,
    );

    const svg = container.querySelector("svg") as SVGSVGElement;
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 800,
      bottom: 360,
      width: 800,
      height: 360,
      toJSON: () => ({}),
    });

    fireEvent.mouseMove(svg, { clientX: 15 });
    expect(screen.getByText("Cierre:")).toBeInTheDocument();
    expect(screen.getByText("Máx / Mín:")).toBeInTheDocument();
    expect(screen.getByText("Volumen:")).toBeInTheDocument();

    fireEvent.mouseLeave(svg);
    expect(screen.queryByText("Cierre:")).not.toBeInTheDocument();
  });

  it("displays positive variation in emerald and negative variation in rose", () => {
    const { rerender } = render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
      />,
    );

    const positiveBadge = screen.getByText("+4.00% (1M)");
    expect(positiveBadge.className).toContain("emerald");

    const fallingBars = [...SAMPLE_BARS].reverse();
    rerender(
      <FinancialTimeSeriesChart
        bars={fallingBars}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote()}
      />,
    );

    const negativeBadge = screen.getByText("-3.85% (1M)");
    expect(negativeBadge.className).toContain("rose");
  });

  it("resets hover tooltip and display currency when activeTicker changes", async () => {
    const user = userEvent.setup();
    const { container, rerender } = render(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="GGAL"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote({ ticker: "GGAL", currency: "ARS" })}
        cclRate={1000}
      />,
    );

    await user.click(screen.getByRole("button", { name: "USD (CCL)" }));
    expect(screen.getByText("US$ 5,20")).toBeInTheDocument();

    const svg = container.querySelector("svg") as SVGSVGElement;
    vi.spyOn(svg, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 800,
      bottom: 360,
      width: 800,
      height: 360,
      toJSON: () => ({}),
    });
    fireEvent.mouseMove(svg, { clientX: 350 });
    expect(screen.getByText("Cierre:")).toBeInTheDocument();

    rerender(
      <FinancialTimeSeriesChart
        bars={SAMPLE_BARS}
        activeTicker="YPFD"
        timeframe="1M"
        onTimeframeChange={vi.fn()}
        quote={makeQuote({ ticker: "YPFD", currency: "ARS" })}
        cclRate={1000}
      />,
    );

    expect(screen.queryByText("Cierre:")).not.toBeInTheDocument();
    expect(screen.getByText("$ 5.200,00")).toBeInTheDocument();
  });

  it("shows the active quote price in the header, whatever the last bar says", () => {
    const props = {
      activeTicker: "GGAL",
      timeframe: "1M" as const,
      onTimeframeChange: vi.fn(),
      quote: makeQuote({ last_price: 30060 }),
    };
    const { rerender } = render(<FinancialTimeSeriesChart {...props} bars={SAMPLE_BARS} />);
    expect(screen.getByText(formatMoney(30060, "ARS"))).toBeInTheDocument();

    rerender(<FinancialTimeSeriesChart {...props} bars={SAMPLE_BARS.slice(0, 2)} />);
    expect(screen.getByText(formatMoney(30060, "ARS"))).toBeInTheDocument();
  });
});
