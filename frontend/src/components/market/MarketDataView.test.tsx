import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MarketDataView } from "@/components/market/MarketDataView";
import { useMarketStream } from "@/hooks/useMarketStream";
import { apiClient } from "@/lib/apiClient";
import { formatMoney } from "@/lib/formatters";
import type { MarketSnapshotFrameData } from "@/lib/marketStream";
import { renderWithProviders } from "@/test/render";

vi.mock("@/hooks/useMarketStream", () => ({ useMarketStream: vi.fn() }));

const mockedStream = vi.mocked(useMarketStream);
const REAL_PRICE = 30_060;

let backendUp = true;
let historyUp = true;
let restPrice = REAL_PRICE;
let historyClose = REAL_PRICE;

function livePayload() {
  return {
    data_source: "YAHOO_BCBA_LIVE_5S",
    ccl_rate: 1650,
    mep_rate: 1580,
    updated_at: new Date().toISOString(),
    data_freshness: "LIVE",
    last_real_update_at: new Date().toISOString(),
    age_seconds: 1,
    fx_data_freshness: "LIVE",
    fx_last_real_update_at: new Date().toISOString(),
    quotes: [
      {
        ticker: "GGAL",
        name: "Grupo Financiero Galicia S.A.",
        asset_type: "STOCK",
        currency: "ARS",
        last_price: restPrice,
        previous_close: 29_500,
        change_pct: 1.9,
        change_nominal: 560,
        updated_at: new Date().toISOString(),
      },
    ],
  };
}

function useStreamAs(transport: "ws" | "polling", snapshot: MarketSnapshotFrameData | null) {
  mockedStream.mockReturnValue({
    transport,
    getLastSnapshot: () => snapshot,
    getTransport: () => transport,
  });
}

function chartHeaderText(): string {
  const heading = screen.getByRole("heading", { level: 3, name: "GGAL" });
  return heading.parentElement?.parentElement?.textContent ?? "";
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("MarketDataView market data integrity", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    backendUp = true;
    historyUp = true;
    restPrice = REAL_PRICE;
    historyClose = REAL_PRICE;
    useStreamAs("polling", null);
    vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
      if (!backendUp) throw new Error("backend down");
      if (url === "/market/live-quotes") return { data: { data: livePayload() } };
      if (!historyUp) throw new Error("history down");
      const bar = { open: historyClose, high: historyClose, low: historyClose };
      return {
        data: {
          data: [
            { ...bar, timestamp: "2026-12-19T14:00:00Z", close: historyClose, volume: 10 },
            { ...bar, timestamp: "2026-12-20T14:00:00Z", close: historyClose, volume: 10 },
          ],
        },
      };
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("keeps the last real quote in the chart header while the backend is down", async () => {
    renderWithProviders(<MarketDataView />);
    await advance(100);
    expect(chartHeaderText()).toContain(formatMoney(REAL_PRICE, "ARS"));

    backendUp = false;
    await advance(11_000);

    expect(chartHeaderText()).toContain(formatMoney(REAL_PRICE, "ARS"));
  });

  it("never draws seed history when the backend has not answered", async () => {
    historyUp = false;
    renderWithProviders(<MarketDataView />);
    await advance(5_000);

    expect(screen.getByText(/No existen registros de cotizaciones/)).toBeInTheDocument();
    expect(chartHeaderText()).toContain(formatMoney(REAL_PRICE, "ARS"));
  });

  it("shows the quote price, not a history tick, after the backend returns", async () => {
    renderWithProviders(<MarketDataView />);
    await advance(100);
    historyClose = 30_199;
    await advance(5_100);

    expect(chartHeaderText()).toContain(formatMoney(REAL_PRICE, "ARS"));
    expect(chartHeaderText()).not.toContain(formatMoney(30_199, "ARS"));
  });

  it("ages the freshness banner during an outage and flags FX as stale", async () => {
    renderWithProviders(<MarketDataView />);
    await advance(100);

    backendUp = false;
    await advance(125_000);

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/última cotización real hace 2 min/);
    expect(alert).toHaveTextContent(/Tipo de cambio CCL\/MEP desactualizado/);
  });

  it("does not let the reconciliation GET bring simulated prices back over ws", async () => {
    restPrice = 30_111;
    useStreamAs("ws", {
      generated_at: new Date().toISOString(),
      real_prices: {},
      quotes: { GGAL: { base_price: REAL_PRICE, previous_close: 29_500 } },
      fx: { ccl: 1650, mep: 1580 },
      freshness: {
        data_freshness: "LIVE",
        last_real_update_at: new Date().toISOString(),
        stale_after_seconds: 600,
        delayed_after_seconds: 90,
        age_seconds: 1,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: new Date().toISOString(),
      },
      received_at: Date.now(),
    });
    renderWithProviders(<MarketDataView />);
    await advance(61_000);

    expect(chartHeaderText()).toContain(formatMoney(REAL_PRICE, "ARS"));
    expect(screen.queryByText(formatMoney(30_111, "ARS"))).not.toBeInTheDocument();
  });
});
