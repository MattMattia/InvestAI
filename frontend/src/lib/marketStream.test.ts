import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient } from "@/lib/apiClient";
import { fetchMarketFeed } from "@/lib/marketFeed";
import {
  isRealFeedPayload,
  type MarketSnapshotFrameData,
  mergeMarketSnapshot,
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
});
