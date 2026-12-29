import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "@/lib/apiClient";
import { fetchMarketFeed } from "@/lib/marketFeed";
import {
  isRealFeedPayload,
  type MarketSnapshotFrameData,
  mergeMarketSnapshot,
  parseWsFrame,
} from "@/lib/marketStream";
import { marketKeys } from "@/lib/queryKeys";
import { type LiveMarketFeedPayload, marketService } from "@/services/marketService";

function makeFeed(overrides: Partial<LiveMarketFeedPayload> = {}): LiveMarketFeedPayload {
  return {
    data_source: "YAHOO_LIVE",
    ccl_rate: 1650,
    mep_rate: 1580,
    updated_at: "2026-12-26T15:01:05Z",
    data_freshness: "LIVE",
    last_real_update_at: "2026-12-26T15:01:00Z",
    stale_after_seconds: 600,
    delayed_after_seconds: 90,
    age_seconds: 5,
    received_at: 1_000,
    fx_data_freshness: "LIVE",
    fx_last_real_update_at: "2026-12-26T15:01:00Z",
    quotes: [
      {
        ticker: "GGAL",
        name: "Grupo Financiero Galicia S.A.",
        asset_type: "STOCK",
        currency: "ARS",
        last_price: 5700,
        open_price: 5600,
        high_price: 5720,
        low_price: 5580,
        previous_close: 5500,
        change_pct: 3.64,
        change_nominal: 200,
        updated_at: "2026-12-26T15:01:05Z",
        data_source: "YAHOO_LIVE",
        data_freshness: "LIVE",
        last_real_update_at: "2026-12-26T15:01:00Z",
      },
      {
        ticker: "AL30",
        name: "Bono AL30",
        asset_type: "BOND",
        currency: "ARS",
        last_price: 83870,
        previous_close: 83000,
        change_pct: 1.05,
        change_nominal: 870,
        updated_at: "2026-12-26T15:01:05Z",
        data_source: "CACHE_FALLBACK",
        data_freshness: "STALE",
        last_real_update_at: null,
      },
    ],
    ...overrides,
  };
}

function makeSnapshot(overrides: Partial<MarketSnapshotFrameData> = {}): MarketSnapshotFrameData {
  return {
    generated_at: "2026-12-26T15:01:20Z",
    received_at: 2_000,
    real_prices: {
      GGAL: {
        price: 5710,
        previous_close: 5500,
        source: "YAHOO_LIVE",
        observed_at: "2026-12-26T15:01:10Z",
      },
    },
    quotes: {
      GGAL: {
        name: "Grupo Financiero Galicia S.A.",
        asset_type: "STOCK",
        currency: "ARS",
        base_price: 5710,
        previous_close: 5500,
      },
    },
    fx: { ccl: 1660, mep: 1590 },
    freshness: {
      data_freshness: "LIVE",
      last_real_update_at: "2026-12-26T15:01:10Z",
      stale_after_seconds: 600,
      delayed_after_seconds: 90,
      age_seconds: 10,
      fx_data_freshness: "LIVE",
      fx_last_real_update_at: "2026-12-26T15:01:10Z",
    },
    ...overrides,
  };
}

describe("marketStream & marketFeed L-08c rules", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  describe("isRealFeedPayload", () => {
    it("returns false for CACHE_FALLBACK root or when every quote is CACHE_FALLBACK", () => {
      expect(isRealFeedPayload(undefined)).toBe(false);
      expect(isRealFeedPayload(makeFeed({ data_source: "CACHE_FALLBACK" }))).toBe(false);
      expect(isRealFeedPayload(makeFeed({ quotes: [] }))).toBe(false);
      expect(
        isRealFeedPayload(
          makeFeed({
            data_source: "YAHOO_LIVE",
            quotes: [
              {
                ticker: "AL30",
                name: "AL30",
                asset_type: "BOND",
                currency: "ARS",
                last_price: 83870,
                change_pct: 0,
                change_nominal: 0,
                updated_at: "2026-12-26T15:00:00Z",
                data_source: "CACHE_FALLBACK",
              },
            ],
          }),
        ),
      ).toBe(false);
      expect(isRealFeedPayload(makeFeed())).toBe(true);
    });
  });

  describe("mergeMarketSnapshot (OBS-G1-14b)", () => {
    it("ignores an older quote even when snapshot generated_at is newer than GET updated_at", () => {
      const prev = makeFeed();
      const olderSnapshot = makeSnapshot({
        generated_at: "2026-12-26T15:02:00Z",
        received_at: 3_000,
        real_prices: {
          GGAL: {
            price: 5650,
            previous_close: 5500,
            source: "YAHOO_LIVE",
            observed_at: "2026-12-26T15:00:20Z",
          },
        },
        quotes: {
          GGAL: {
            base_price: 5650,
            previous_close: 5500,
          },
        },
        freshness: {
          data_freshness: "DELAYED",
          last_real_update_at: "2026-12-26T15:00:20Z",
          stale_after_seconds: 600,
          delayed_after_seconds: 90,
          age_seconds: 100,
          fx_data_freshness: "DELAYED",
          fx_last_real_update_at: "2026-12-26T15:00:20Z",
        },
      });

      const merged = mergeMarketSnapshot(prev, olderSnapshot);
      const ggal = merged.quotes.find((q) => q.ticker === "GGAL");
      expect(ggal?.last_price).toBe(5700);
      expect(ggal?.last_real_update_at).toBe("2026-12-26T15:01:00Z");
      expect(merged.ccl_rate).toBe(1650);
      expect(merged.mep_rate).toBe(1580);
      expect(merged.data_freshness).toBe("LIVE");
      expect(merged.received_at).toBe(1_000);
      expect(merged.updated_at).toBe("2026-12-26T15:02:00Z");
    });

    it("applies a newer observed_at quote even when snapshot generated_at is earlier than GET updated_at", () => {
      const prev = makeFeed({ updated_at: "2026-12-26T15:02:00Z" });
      const newerObserved = makeSnapshot({
        generated_at: "2026-12-26T15:01:50Z",
        real_prices: {
          GGAL: {
            price: 5710,
            previous_close: 5500,
            source: "GOOGLE_BCBA_LIVE",
            observed_at: "2026-12-26T15:01:10Z",
          },
        },
        quotes: {
          GGAL: {
            base_price: 5710,
            previous_close: 5500,
          },
        },
      });

      const merged = mergeMarketSnapshot(prev, newerObserved);
      const ggal = merged.quotes.find((q) => q.ticker === "GGAL");
      expect(ggal?.last_price).toBe(5710);
      expect(ggal?.data_source).toBe("GOOGLE_BCBA_LIVE");
      expect(ggal?.last_real_update_at).toBe("2026-12-26T15:01:10Z");
      // age = 15:01:50 - 15:01:10 = 40s <= 90s -> LIVE
      expect(ggal?.data_freshness).toBe("LIVE");
      // Root data_source recalculated from merged quotes: GOOGLE_BCBA_LIVE + CACHE_FALLBACK -> GOOGLE_BCBA_LIVE
      expect(merged.data_source).toBe("GOOGLE_BCBA_LIVE");
      // updated_at keeps the greater timestamp
      expect(merged.updated_at).toBe("2026-12-26T15:02:00Z");
    });

    it("recalculates per-quote freshness from generated_at - observed_at and leaves seed quotes without real_prices intact", () => {
      const prev = makeFeed({
        quotes: [
          ...makeFeed().quotes,
          {
            ticker: "YPFD",
            name: "YPF",
            asset_type: "STOCK",
            currency: "ARS",
            last_price: 30000,
            change_pct: 0,
            change_nominal: 0,
            updated_at: "2026-12-26T15:00:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T15:00:00Z",
          },
        ],
      });
      const snapshot = makeSnapshot({
        generated_at: "2026-12-26T15:04:00Z",
        real_prices: {
          GGAL: {
            price: 5750,
            source: "GOOGLE_BCBA_LIVE",
            observed_at: "2026-12-26T15:01:30Z", // 150s -> DELAYED (>90, <=600)
          },
        },
        quotes: {
          GGAL: { base_price: 5750, previous_close: 5500 },
          AL30: { base_price: 99999, previous_close: 83000 },
        },
      });

      const merged = mergeMarketSnapshot(prev, snapshot);
      const ggal = merged.quotes.find((q) => q.ticker === "GGAL");
      const al30 = merged.quotes.find((q) => q.ticker === "AL30");
      expect(ggal?.data_freshness).toBe("DELAYED");
      expect(al30?.last_price).toBe(83870);
      expect(al30?.data_source).toBe("CACHE_FALLBACK");
      // GGAL=GOOGLE_BCBA_LIVE, YPFD=YAHOO_LIVE -> MULTI_SOURCE_LIVE
      expect(merged.data_source).toBe("MULTI_SOURCE_LIVE");
    });

    it("ignores null fx_last_real_update_at and keeps previous real FX rates", () => {
      const prev = makeFeed();
      const snapshot = makeSnapshot({
        fx: { ccl: 1668.8, mep: 1581.1 },
        freshness: {
          data_freshness: "LIVE",
          last_real_update_at: "2026-12-26T15:01:10Z",
          stale_after_seconds: 600,
          delayed_after_seconds: 90,
          age_seconds: 10,
          fx_data_freshness: "STALE",
          fx_last_real_update_at: null,
        },
      });

      const merged = mergeMarketSnapshot(prev, snapshot);
      expect(merged.ccl_rate).toBe(1650);
      expect(merged.mep_rate).toBe(1580);
      expect(merged.fx_data_freshness).toBe("LIVE");
      expect(merged.fx_last_real_update_at).toBe("2026-12-26T15:01:00Z");
    });
  });

  describe("marketService & fetchMarketFeed", () => {
    it("returns empty quotes and null FX rates when backend is offline on getLiveMarketFeed", async () => {
      vi.spyOn(apiClient, "get").mockRejectedValueOnce(new Error("network error"));

      const feed = await marketService.getLiveMarketFeed("ALL");
      expect(feed.quotes).toEqual([]);
      expect(feed.ccl_rate).toBeNull();
      expect(feed.mep_rate).toBeNull();
      expect(feed.data_source).toBe("CACHE_FALLBACK");
      expect(feed.data_freshness).toBe("STALE");
      expect(feed.fx_data_freshness).toBe("STALE");
      expect(feed.last_real_update_at).toBeNull();
      expect(feed.fx_last_real_update_at).toBeNull();
    });

    it("nullifies ccl_rate and mep_rate when fx_last_real_update_at is null", async () => {
      vi.spyOn(apiClient, "get").mockResolvedValueOnce({
        data: {
          data: {
            quotes: [
              {
                ticker: "GGAL",
                name: "Galicia",
                asset_type: "STOCK",
                currency: "ARS",
                last_price: 5600,
                data_source: "YAHOO_LIVE",
              },
            ],
            ccl_rate: 1668.8,
            mep_rate: 1581.1,
            fx_last_real_update_at: null,
            fx_data_freshness: "STALE",
          },
        },
      });

      const feed = await marketService.getLiveMarketFeed("ALL");
      expect(feed.ccl_rate).toBeNull();
      expect(feed.mep_rate).toBeNull();
      expect(feed.data_source).toBe("CACHE_FALLBACK");
      expect(feed.quotes[0]?.data_source).toBe("YAHOO_LIVE");
    });

    it("returns [] on 200 OK empty history without throwing", async () => {
      vi.spyOn(apiClient, "get").mockResolvedValueOnce({ data: { data: [] } });
      await expect(marketService.getHistoricalBars("AL30", "1M")).resolves.toEqual([]);
    });

    it("fetchMarketFeed preserves previous real feed with root and every quote marked STALE on CACHE_FALLBACK", async () => {
      const client = new QueryClient();
      const real = makeFeed();
      client.setQueryData(marketKeys.quotes("ALL"), real);
      vi.spyOn(apiClient, "get").mockRejectedValueOnce(new Error("outage"));

      const degraded = await fetchMarketFeed(client, false);
      expect(degraded.data_freshness).toBe("STALE");
      expect(degraded.fx_data_freshness).toBe("STALE");
      expect(degraded.quotes[0]?.last_price).toBe(5700);
      expect(degraded.quotes.every((q) => q.data_freshness === "STALE")).toBe(true);
    });

    it("fetchMarketFeed keeps a newer price that arrived over ws while the request was failing", async () => {
      const client = new QueryClient();
      const real = makeFeed();
      client.setQueryData(marketKeys.quotes("ALL"), real);
      vi.spyOn(apiClient, "get").mockImplementationOnce(async () => {
        client.setQueryData(marketKeys.quotes("ALL"), {
          ...real,
          last_real_update_at: "2026-12-26T15:01:10Z",
          quotes: real.quotes.map((q) =>
            q.ticker === "GGAL"
              ? { ...q, last_price: 5710, last_real_update_at: "2026-12-26T15:01:10Z" }
              : q,
          ),
        });
        throw new Error("outage");
      });

      const degraded = await fetchMarketFeed(client, false);
      expect(degraded.last_real_update_at).toBe("2026-12-26T15:01:10Z");
      expect(degraded.quotes[0]?.last_price).toBe(5710);
      expect(degraded.quotes[0]?.data_freshness).toBe("STALE");
    });
  });

  describe("L-09 WS v=1 extensions, sessions, and CEDEAR overnight gaps", () => {
    it("Criterion 8: applies volume_shares, high_price, low_price, and cedear_gaps from WS without REST reload", () => {
      const prev = makeFeed({
        is_market_open: false,
        quotes: [
          {
            ticker: "NVDA",
            name: "NVIDIA CEDEAR",
            asset_type: "CEDEAR",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CLOSED",
            market_open: false,
            last_price: 15000,
            high_price: 15100,
            low_price: 14950,
            previous_close: 14800,
            change_pct: 1.35,
            change_nominal: 200,
            volume_shares: 100000,
            updated_at: "2026-12-26T21:00:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:00:00Z",
          },
        ],
      });

      const rawFrame = JSON.stringify({
        v: 1,
        type: "market.snapshot",
        ts: "2026-12-26T21:05:00Z",
        data: {
          generated_at: "2026-12-26T21:05:00Z",
          real_prices: {
            NVDA: {
              price: 15150,
              previous_close: 14800,
              source: "YAHOO_LIVE",
              observed_at: "2026-12-26T21:04:00Z",
            },
          },
          quotes: {
            NVDA: {
              base_price: 15150,
              previous_close: 14800,
              high_price: 15300,
              low_price: 14900,
              volume_shares: 520000,
            },
          },
          fx: { ccl: 1751.3, mep: 1700.0 },
          freshness: {
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:04:00Z",
            stale_after_seconds: 600,
            delayed_after_seconds: 90,
            age_seconds: 60,
            fx_data_freshness: "LIVE",
            fx_last_real_update_at: "2026-12-26T21:04:00Z",
          },
          cedear_gaps: {
            NVDA: {
              ticker: "NVDA",
              underlying_ticker: "NVDA",
              ratio: 24,
              theoretical_price_ars: 15250.5,
              gap_nominal_ars: 100.5,
              gap_pct: 0.66,
              byma_close_ars: 15150,
              byma_close_at: "2026-12-26T21:00:00Z",
              us_price_usd: 209.0,
              us_price_at: "2026-12-26T21:03:00Z",
              us_price_session: "POST_MARKET",
              us_current_session: "POST_MARKET",
              ccl_rate: 1751.3,
              ccl_observed_at: "2026-12-26T21:04:00Z",
              overnight_source_available: true,
              gap_reason: null,
            },
          },
        },
      });

      const parsed = parseWsFrame(rawFrame);
      expect(parsed?.type).toBe("market.snapshot");
      if (parsed?.type !== "market.snapshot") return;

      const merged = mergeMarketSnapshot(prev, parsed.data);
      const nvda = merged.quotes.find((q) => q.ticker === "NVDA");
      expect(nvda?.volume_shares).toBe(520000);
      expect(nvda?.high_price).toBe(15300);
      expect(nvda?.low_price).toBe(14900);
      expect(nvda?.overnight_gap?.gap_pct).toBe(0.66);
      expect(nvda?.overnight_gap?.theoretical_price_ars).toBe(15250.5);
    });

    it("accepts volume_shares=0 as valid and only replaces high_price/low_price when > 0", () => {
      const prev = makeFeed({
        quotes: [
          {
            ...makeFeed().quotes[0],
            high_price: 5720,
            low_price: 5580,
            volume_shares: 12000,
          },
        ],
      });

      const parsed = parseWsFrame(
        JSON.stringify({
          v: 1,
          type: "market.snapshot",
          ts: "2026-12-26T15:02:00Z",
          data: {
            generated_at: "2026-12-26T15:02:00Z",
            real_prices: {
              GGAL: {
                price: 5705,
                previous_close: 5500,
                source: "YAHOO_LIVE",
                observed_at: "2026-12-26T15:01:30Z",
              },
            },
            quotes: {
              GGAL: {
                base_price: 5705,
                previous_close: 5500,
                high_price: 0,
                low_price: -10,
                volume_shares: 0,
              },
            },
            fx: { ccl: 1650, mep: 1580 },
            freshness: {
              data_freshness: "LIVE",
              last_real_update_at: "2026-12-26T15:01:30Z",
              stale_after_seconds: 600,
              delayed_after_seconds: 90,
              age_seconds: 30,
              fx_data_freshness: "LIVE",
              fx_last_real_update_at: "2026-12-26T15:01:30Z",
            },
          },
        }),
      );
      expect(parsed?.type).toBe("market.snapshot");
      if (parsed?.type !== "market.snapshot") return;

      const merged = mergeMarketSnapshot(prev, parsed.data);
      const ggal = merged.quotes[0];
      expect(ggal?.volume_shares).toBe(0);
      expect(ggal?.high_price).toBe(5720);
      expect(ggal?.low_price).toBe(5580);
    });

    it("keeps legacy v=1 frames working without erasing existing gaps/sessions and discards invalid optional fields in isolation", () => {
      const existingGap = {
        theoretical_price_ars: 21606.08,
        gap_pct: -0.34,
        gap_nominal_ars: -73.92,
        byma_close_ars: 21680,
        byma_close_at: "2026-12-26T21:00:00Z",
        us_price_usd: 740.23,
        us_price_at: "2026-12-27T00:55:00Z",
        us_price_session: "POST_MARKET" as const,
        us_current_session: "POST_MARKET" as const,
        ccl_rate: 1751.3,
        ccl_observed_at: "2026-12-27T00:58:00Z",
        ratio: 60,
        overnight_source_available: true,
        gap_reason: null,
      };
      const prev = makeFeed({
        is_market_open: false,
        sessions: { BYMA_EQUITY: { state: "CLOSED", is_trading_active: false } },
        quotes: [
          {
            ticker: "SPY",
            name: "SPY CEDEAR",
            asset_type: "CEDEAR",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CLOSED",
            market_open: false,
            last_price: 21680,
            change_pct: 0,
            change_nominal: 0,
            updated_at: "2026-12-26T21:00:00Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:00:00Z",
            overnight_gap: existingGap,
          },
        ],
      });

      // Legacy v=1 frame with no cedear_gaps or sessions
      const legacy = parseWsFrame(
        JSON.stringify({
          v: 1,
          type: "market.snapshot",
          ts: "2026-12-26T21:10:00Z",
          data: {
            generated_at: "2026-12-26T21:10:00Z",
            real_prices: {},
            quotes: {},
            fx: { ccl: 1751.3, mep: 1700 },
            freshness: {
              data_freshness: "LIVE",
              last_real_update_at: "2026-12-26T21:00:00Z",
              stale_after_seconds: 600,
              delayed_after_seconds: 90,
              age_seconds: 10,
              fx_data_freshness: "LIVE",
              fx_last_real_update_at: "2026-12-26T21:00:00Z",
            },
          },
        }),
      );
      expect(legacy?.type).toBe("market.snapshot");
      if (legacy?.type !== "market.snapshot") return;

      const afterLegacy = mergeMarketSnapshot(prev, legacy.data);
      expect(afterLegacy.is_market_open).toBe(false);
      expect(afterLegacy.quotes[0]?.overnight_gap?.gap_pct).toBe(-0.34);
      expect(afterLegacy.quotes[0]?.session_state).toBe("CLOSED");

      // Frame with corrupt optional cedear_gaps and sessions must still parse the rest of the frame
      const partialInvalid = parseWsFrame(
        JSON.stringify({
          v: 1,
          type: "market.snapshot",
          ts: "2026-12-26T21:15:00Z",
          data: {
            generated_at: "2026-12-26T21:15:00Z",
            real_prices: {
              SPY: {
                price: 21700,
                previous_close: 21500,
                source: "YAHOO_LIVE",
                observed_at: "2026-12-26T21:14:00Z",
              },
            },
            quotes: {
              SPY: {
                base_price: 21700,
                previous_close: 21500,
                volume_shares: "invalid-volume",
              },
            },
            fx: { ccl: 1751.3, mep: 1700 },
            freshness: {
              data_freshness: "LIVE",
              last_real_update_at: "2026-12-26T21:14:00Z",
              stale_after_seconds: 600,
              delayed_after_seconds: 90,
              age_seconds: 60,
              fx_data_freshness: "LIVE",
              fx_last_real_update_at: "2026-12-26T21:14:00Z",
            },
            cedear_gaps: {
              SPY: { broken: true },
            },
            sessions: {
              BYMA_EQUITY: "invalid-session",
            },
          },
        }),
      );
      expect(partialInvalid?.type).toBe("market.snapshot");
      if (partialInvalid?.type !== "market.snapshot") return;
      const afterInvalid = mergeMarketSnapshot(prev, partialInvalid.data);
      expect(afterInvalid.quotes[0]?.last_price).toBe(21700);
      expect(afterInvalid.quotes[0]?.overnight_gap?.gap_pct).toBe(-0.34);
    });

    it("Criterion 9: applies cedear_gaps and sessions without a new price, replaces gap when gap_pct is null, and ignores rows without market_calendar", () => {
      const prev = makeFeed({
        is_market_open: true,
        quotes: [
          {
            ticker: "SPY",
            name: "SPY CEDEAR",
            asset_type: "CEDEAR",
            currency: "ARS",
            market_calendar: "BYMA_EQUITY",
            session_state: "CORE",
            market_open: true,
            last_price: 21680,
            change_pct: 0.5,
            change_nominal: 100,
            updated_at: "2026-12-26T21:00:05Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:00:00Z",
            overnight_gap: {
              theoretical_price_ars: null,
              gap_pct: null,
              gap_nominal_ars: null,
              byma_close_ars: 21680,
              byma_close_at: "2026-12-26T21:00:00Z",
              us_price_usd: null,
              us_price_at: null,
              us_price_session: null,
              us_current_session: "CORE",
              ccl_rate: 1751.3,
              ccl_observed_at: "2026-12-26T21:00:00Z",
              ratio: 60,
              overnight_source_available: true,
              gap_reason: "BYMA_MARKET_OPEN",
            },
          },
          {
            ticker: "NO_CAL",
            name: "Sin Calendario",
            asset_type: "STOCK",
            currency: "ARS",
            session_state: "CORE",
            market_open: true,
            last_price: 1000,
            change_pct: 0,
            change_nominal: 0,
            updated_at: "2026-12-26T21:00:05Z",
            data_source: "YAHOO_LIVE",
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:00:00Z",
          },
        ],
      });

      const snapshot1 = makeSnapshot({
        generated_at: "2026-12-26T21:30:00Z",
        real_prices: {
          SPY: {
            price: 99999,
            previous_close: 21500,
            source: "YAHOO_LIVE",
            observed_at: "2026-12-26T21:00:00Z", // exact same last_real_update_at
          },
        },
        quotes: {
          SPY: {
            base_price: 99999,
            previous_close: 21500,
          },
        },
        sessions: {
          BYMA_EQUITY: { state: "CLOSED", is_trading_active: false },
        },
        cedear_gaps: {
          SPY: {
            theoretical_price_ars: 21606.08,
            gap_pct: -0.34,
            gap_nominal_ars: -73.92,
            byma_close_ars: 21680,
            byma_close_at: "2026-12-26T21:00:00Z",
            us_price_usd: 740.23,
            us_price_at: "2026-12-26T21:25:00Z",
            us_price_session: "POST_MARKET",
            us_current_session: "POST_MARKET",
            ccl_rate: 1751.3,
            ccl_observed_at: "2026-12-26T21:28:00Z",
            ratio: 60,
            overnight_source_available: true,
            gap_reason: null,
          },
        },
      });

      const merged1 = mergeMarketSnapshot(prev, snapshot1);
      expect(merged1.is_market_open).toBe(false);
      const spy1 = merged1.quotes.find((q) => q.ticker === "SPY");
      expect(spy1?.last_price).toBe(21680);
      expect(spy1?.updated_at).toBe("2026-12-26T21:00:05Z");
      expect(spy1?.last_real_update_at).toBe("2026-12-26T21:00:00Z");
      expect(spy1?.session_state).toBe("CLOSED");
      expect(spy1?.market_open).toBe(false);
      expect(spy1?.overnight_gap?.gap_pct).toBe(-0.34);

      // Species without market_calendar must NOT change state from sessions
      const noCal = merged1.quotes.find((q) => q.ticker === "NO_CAL");
      expect(noCal?.session_state).toBe("CORE");
      expect(noCal?.market_open).toBe(true);

      // Subsequent frame with gap_pct: null must REPLACE previous calculated gap (never retain old number)
      const snapshot2 = makeSnapshot({
        generated_at: "2026-12-26T21:45:00Z",
        real_prices: {},
        quotes: {},
        cedear_gaps: {
          SPY: {
            theoretical_price_ars: null,
            gap_pct: null,
            gap_nominal_ars: null,
            byma_close_ars: 21680,
            byma_close_at: "2026-12-26T21:00:00Z",
            us_price_usd: 740.23,
            us_price_at: "2026-12-26T21:25:00Z",
            us_price_session: "POST_MARKET",
            us_current_session: "POST_MARKET",
            ccl_rate: null,
            ccl_observed_at: null,
            ratio: 60,
            overnight_source_available: true,
            gap_reason: "STALE_CCL",
          },
        },
      });

      const merged2 = mergeMarketSnapshot(merged1, snapshot2);
      const spy2 = merged2.quotes.find((q) => q.ticker === "SPY");
      expect(spy2?.overnight_gap?.gap_pct).toBeNull();
      expect(spy2?.overnight_gap?.theoretical_price_ars).toBeNull();
      expect(spy2?.overnight_gap?.gap_reason).toBe("STALE_CCL");
    });

    it("clears the outage STALE mark from rows when WS confirms the same price is still current", () => {
      const base = makeFeed();
      const preserved = makeFeed({
        is_degraded: true,
        data_freshness: "STALE",
        quotes: base.quotes.map((quote) => ({ ...quote, data_freshness: "STALE" })),
      });
      const snapshot = makeSnapshot({
        real_prices: {
          GGAL: { price: 5700, source: "YAHOO_LIVE", observed_at: "2026-12-26T15:01:00Z" },
        },
        freshness: {
          ...makeSnapshot().freshness,
          last_real_update_at: "2026-12-26T15:01:00Z",
        },
      });

      const merged = mergeMarketSnapshot(preserved, snapshot);
      const ggal = merged.quotes.find((q) => q.ticker === "GGAL");
      expect(merged.data_freshness).toBe("LIVE");
      expect(ggal?.data_freshness).toBe("LIVE");
      expect(ggal?.last_price).toBe(5700);
      expect(ggal?.last_real_update_at).toBe("2026-12-26T15:01:00Z");
      expect(merged.quotes.find((q) => q.ticker === "AL30")?.data_freshness).toBe("STALE");
    });

    it("marketService.getLiveMarketFeed preserves market_calendar, session_state, overnight_gap, and root sessions", async () => {
      vi.spyOn(apiClient, "get").mockResolvedValueOnce({
        data: {
          data: {
            quotes: [
              {
                ticker: "SPY",
                name: "SPY CEDEAR",
                asset_type: "CEDEAR",
                currency: "ARS",
                market_calendar: "BYMA_EQUITY",
                session_state: "CLOSED",
                market_open: false,
                last_price: 21680,
                data_source: "YAHOO_LIVE",
                data_freshness: "LIVE",
                last_real_update_at: "2026-12-26T21:25:00Z",
                overnight_gap: {
                  ticker: "SPY",
                  theoretical_price_ars: 21606.08,
                  gap_pct: -0.34,
                  gap_nominal_ars: -73.92,
                  byma_close_ars: 21680,
                  byma_close_at: "2026-12-26T21:00:00Z",
                  us_price_usd: 740.23,
                  us_price_at: "2026-12-27T00:55:00Z",
                  us_price_session: "POST_MARKET",
                  us_current_session: "POST_MARKET",
                  ccl_rate: 1751.3,
                  ccl_observed_at: "2026-12-27T00:58:00Z",
                  ratio: 60,
                  overnight_source_available: true,
                  gap_reason: null,
                },
              },
            ],
            ccl_rate: 1751.3,
            mep_rate: 1700.0,
            data_source: "YAHOO_LIVE",
            is_market_open: false,
            sessions: {
              BYMA_EQUITY: { state: "CLOSED", is_trading_active: false },
              US_EQUITIES_23X5: { state: "POST_MARKET", is_trading_active: false },
            },
            data_freshness: "LIVE",
            last_real_update_at: "2026-12-26T21:25:00Z",
            fx_data_freshness: "LIVE",
            fx_last_real_update_at: "2026-12-27T00:58:00Z",
          },
        },
      });

      const feed = await marketService.getLiveMarketFeed("ALL");
      expect(feed.sessions?.BYMA_EQUITY).toEqual({ state: "CLOSED", is_trading_active: false });
      expect(feed.quotes[0]?.market_calendar).toBe("BYMA_EQUITY");
      expect(feed.quotes[0]?.session_state).toBe("CLOSED");
      expect(feed.quotes[0]?.overnight_gap?.gap_pct).toBe(-0.34);
      expect(feed.quotes[0]?.overnight_gap?.theoretical_price_ars).toBe(21606.08);
    });
  });
});
