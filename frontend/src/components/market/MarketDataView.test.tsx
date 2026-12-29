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
    data_source: "YAHOO_LIVE",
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

    expect(
      screen.getByText(
        "No se pudo cargar el historial de GGAL. Verifique la conexión con el servidor.",
      ),
    ).toBeInTheDocument();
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
      real_prices: {
        GGAL: {
          price: REAL_PRICE,
          previous_close: 29_500,
          source: "YAHOO_LIVE",
          observed_at: new Date().toISOString(),
        },
      },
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

  it("Criterion 1: shows offline alert, zero quote rows, dash FX rates, and disabled currency toggle when backend fails on first load", async () => {
    backendUp = false;
    renderWithProviders(<MarketDataView />);
    await advance(100);

    expect(
      screen.getByText(
        "No se pudo conectar con el servidor de cotizaciones. Sin precios disponibles.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("FUENTE NO DISPONIBLE")).toBeInTheDocument();
    expect(screen.getByText("Mostrando 0 especies de BYMA")).toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByRole("button", { name: "USD (CCL)" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "USD (CCL)" })).toHaveAttribute(
      "title",
      "Sin tipo de cambio CCL real disponible",
    );
  });

  it("Criterion 2: preserves last real quote marked STALE on subsequent outage", async () => {
    restPrice = 5600;
    renderWithProviders(<MarketDataView />);
    await advance(100);
    expect(screen.getAllByText(formatMoney(5600, "ARS")).length).toBeGreaterThanOrEqual(1);

    backendUp = false;
    await advance(5_500);

    expect(screen.getAllByText(formatMoney(5600, "ARS")).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("FUENTE NO DISPONIBLE")).toBeInTheDocument();
    expect(screen.getByText("Desactualizado")).toBeInTheDocument();
  });

  it("Criterion 3: keeps newer GET quote against older WS observed_at and updates on newer observed_at", async () => {
    vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
      if (url === "/market/live-quotes") {
        return {
          data: {
            data: {
              ...livePayload(),
              updated_at: "2026-12-26T15:02:00Z",
              last_real_update_at: "2026-12-26T15:01:00Z",
              quotes: [
                {
                  ...livePayload().quotes[0],
                  last_price: 5700,
                  data_source: "YAHOO_LIVE",
                  data_freshness: "LIVE",
                  last_real_update_at: "2026-12-26T15:01:00Z",
                },
              ],
            },
          },
        };
      }
      return {
        data: {
          data: [
            {
              timestamp: "2026-12-25T14:00:00Z",
              open: 5700,
              high: 5700,
              low: 5700,
              close: 5700,
              volume: 10,
            },
          ],
        },
      };
    });

    useStreamAs("ws", {
      generated_at: "2026-12-26T15:02:30Z",
      real_prices: {
        GGAL: { price: 5650, source: "YAHOO_LIVE", observed_at: "2026-12-26T15:00:20Z" },
      },
      quotes: { GGAL: { base_price: 5650, previous_close: 5500 } },
      fx: { ccl: 1650, mep: 1580 },
      freshness: {
        data_freshness: "LIVE",
        last_real_update_at: "2026-12-26T15:00:20Z",
        stale_after_seconds: 600,
        delayed_after_seconds: 90,
        age_seconds: 130,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-12-26T15:00:20Z",
      },
      received_at: Date.now(),
    });

    const { unmount } = renderWithProviders(<MarketDataView />);
    await advance(100);
    expect(chartHeaderText()).toContain(formatMoney(5700, "ARS"));
    expect(chartHeaderText()).not.toContain(formatMoney(5650, "ARS"));
    unmount();

    useStreamAs("ws", {
      generated_at: "2026-12-26T15:01:50Z",
      real_prices: {
        GGAL: { price: 5710, source: "YAHOO_LIVE", observed_at: "2026-12-26T15:01:10Z" },
      },
      quotes: { GGAL: { base_price: 5710, previous_close: 5500 } },
      fx: { ccl: 1650, mep: 1580 },
      freshness: {
        data_freshness: "LIVE",
        last_real_update_at: "2026-12-26T15:01:10Z",
        stale_after_seconds: 600,
        delayed_after_seconds: 90,
        age_seconds: 40,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: "2026-12-26T15:01:10Z",
      },
      received_at: Date.now(),
    });

    renderWithProviders(<MarketDataView />);
    await advance(100);
    expect(chartHeaderText()).toContain(formatMoney(5710, "ARS"));
  });

  it("Criterion 4: renders empty status without skeleton, curve, or seed price for AL30 with empty history", async () => {
    window.location.hash = "#market?ticker=AL30";
    vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
      if (url === "/market/live-quotes") {
        return {
          data: {
            data: {
              ...livePayload(),
              quotes: [
                {
                  ticker: "AL30",
                  name: "Bono República Argentina Step Up 2030 (ARS)",
                  asset_type: "BOND",
                  currency: "ARS",
                  last_price: 83870,
                  previous_close: 83000,
                  change_pct: 1.05,
                  change_nominal: 870,
                  updated_at: new Date().toISOString(),
                  data_source: "CACHE_FALLBACK",
                  data_freshness: "STALE",
                  last_real_update_at: null,
                },
              ],
            },
          },
        };
      }
      return { data: { data: [] } };
    });

    renderWithProviders(<MarketDataView />);
    await advance(100);

    expect(screen.queryByText(/Sincronizando serie real/)).not.toBeInTheDocument();
    expect(screen.queryByTitle("Price time series chart")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Sin datos históricos reales disponibles para AL30 en el período 1M. No se muestran series simuladas.",
    );
    const al30Heading = screen.getByRole("heading", { level: 3, name: "AL30" });
    expect(al30Heading.parentElement?.parentElement?.textContent ?? "").not.toContain(
      formatMoney(83870, "ARS"),
    );
    expect(
      screen.getByText("Métricas de referencia calibradas (no descargadas en vivo)"),
    ).toBeInTheDocument();
    window.location.hash = "";
  });

  it("L-09: hides previous CEDEAR gap on subsequent outage and never preloads theoretical_price_ars in OrderExecutionModal", async () => {
    vi.setSystemTime(new Date("2026-12-27T01:30:00Z"));
    vi.spyOn(apiClient, "get").mockImplementation(async (url: string) => {
      if (!backendUp) throw new Error("backend down");
      if (url === "/market/live-quotes") {
        return {
          data: {
            data: {
              ...livePayload(),
              is_market_open: false,
              sessions: {
                BYMA_EQUITY: { state: "CLOSED", is_trading_active: false },
                US_EQUITIES_23X5: { state: "POST_MARKET", is_trading_active: false },
              },
              quotes: [
                {
                  ticker: "SPY",
                  name: "SPDR S&P 500 ETF Trust (CEDEAR 60:1)",
                  asset_type: "CEDEAR",
                  currency: "ARS",
                  market_calendar: "BYMA_EQUITY",
                  session_state: "CLOSED",
                  market_open: false,
                  last_price: 21680,
                  previous_close: 21500,
                  change_pct: 0.84,
                  change_nominal: 180,
                  updated_at: "2026-12-26T21:25:00Z",
                  data_source: "YAHOO_LIVE",
                  data_freshness: "LIVE",
                  last_real_update_at: "2026-12-26T21:25:00Z",
                  overnight_gap: {
                    ticker: "SPY",
                    ratio: 60,
                    theoretical_price_ars: 21606.08,
                    gap_nominal_ars: -73.92,
                    gap_pct: -0.34,
                    byma_close_ars: 21680,
                    byma_close_at: "2026-12-26T21:00:00Z",
                    us_price_usd: 740.23,
                    us_price_at: "2026-12-27T00:55:00Z",
                    us_price_session: "POST_MARKET",
                    us_current_session: "POST_MARKET",
                    ccl_rate: 1751.3,
                    ccl_observed_at: "2026-12-27T00:58:00Z",
                    overnight_source_available: true,
                    gap_reason: null,
                  },
                },
              ],
            },
          },
        };
      }
      if (url === "/portfolios") {
        return { data: [] };
      }
      return { data: { data: [] } };
    });

    renderWithProviders(<MarketDataView />);
    await advance(100);

    expect(screen.getByText("MERCADO CERRADO")).toBeInTheDocument();
    expect(screen.getByText("ÚLTIMO CIERRE VERIFICADO")).toBeInTheDocument();
    expect(screen.getByText("-0.34%")).toBeInTheDocument();
    expect(screen.getByText(/Teór\.\s+\$ 21\.606,08/)).toBeInTheDocument();

    // Open trade modal and switch to LIMIT to verify initialPrice is last_price, never theoretical_price_ars
    const tradeBtn = screen.getByRole("button", { name: "Operar" });
    await act(async () => {
      tradeBtn.click();
    });
    const limitBtn = screen.getByRole("button", { name: /Límite/i });
    await act(async () => {
      limitBtn.click();
    });
    const priceInput = screen.getByLabelText(/Precio Límite/i) as HTMLInputElement;
    expect(Number(priceInput.value)).toBe(21680);
    expect(Number(priceInput.value)).not.toBe(21606.08);

    // Close modal and simulate outage: old gap must disappear completely
    const closeBtn = screen.getByRole("button", { name: /Cancelar/i });
    await act(async () => {
      closeBtn.click();
    });

    backendUp = false;
    await advance(5_500);

    expect(screen.getByText("FUENTE NO DISPONIBLE")).toBeInTheDocument();
    expect(screen.getByText("Sin datos vigentes")).toBeInTheDocument();
    expect(screen.queryByText("-0.34%")).not.toBeInTheDocument();
    expect(screen.queryByText(/21\.606,08/)).not.toBeInTheDocument();
  });
});
