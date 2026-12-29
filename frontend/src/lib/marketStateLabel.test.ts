import { describe, expect, it } from "vitest";
import {
  deriveMarketVisualState,
  deriveQuoteRowBadge,
  formatBymaCloseDateIfNotToday,
  formatUsSessionTime,
  getCedearGapReasonLabel,
} from "@/lib/marketStateLabel";

describe("marketStateLabel (L-09 Spec 03 §2.3 & §2.2)", () => {
  describe("deriveMarketVisualState", () => {
    it("evaluates source unavailable first even when BYMA is closed (Criterion 6)", () => {
      for (const input of [
        { isOpen: false, dataFreshness: "STALE" as const, hasRealQuotes: true },
        { isOpen: false, dataFreshness: "LIVE" as const, isDegraded: true, hasRealQuotes: true },
        { isOpen: false, dataFreshness: "LIVE" as const, isOffline: true, hasRealQuotes: false },
        { isOpen: false, dataFreshness: "DELAYED" as const, hasRealQuotes: false },
        { isOpen: true, dataFreshness: "STALE" as const, hasRealQuotes: true },
      ]) {
        const state = deriveMarketVisualState(input);
        expect(state.kind).toBe("SOURCE_UNAVAILABLE");
        expect(state.feedBadgeLabel).toBe("FUENTE NO DISPONIBLE");
        expect(state.feedTone).toBe("danger");
        expect(state.bannerMode).toBe("source_unavailable");
        expect(state.showGapData).toBe(false);
        expect(state.sessionBadgeLabel).toBe(input.isOpen ? "MERCADO ABIERTO" : "MERCADO CERRADO");
      }
    });

    it("resolves healthy closed market for both LIVE and DELAYED without delayed warnings (Criterion 5)", () => {
      for (const dataFreshness of ["LIVE", "DELAYED"] as const) {
        const state = deriveMarketVisualState({
          isOpen: false,
          dataFreshness,
          isDegraded: false,
          isOffline: false,
          hasRealQuotes: true,
        });
        expect(state.kind).toBe("MARKET_CLOSED_HEALTHY");
        expect(state.sessionBadgeLabel).toBe("MERCADO CERRADO");
        expect(state.sessionBadgeLabel).not.toMatch(/AFTER-HOURS|MODO CONTINUO/i);
        expect(state.feedBadgeLabel).toBe("ÚLTIMO CIERRE VERIFICADO");
        expect(state.feedTone).toBe("neutral");
        expect(state.bannerMode).toBe("none");
        expect(state.showGapData).toBe(true);
      }
    });

    it("resolves open market LIVE and DELAYED states", () => {
      const openLive = deriveMarketVisualState({
        isOpen: true,
        dataFreshness: "LIVE",
        hasRealQuotes: true,
      });
      expect(openLive.kind).toBe("MARKET_OPEN_LIVE");
      expect(openLive.sessionBadgeLabel).toBe("MERCADO ABIERTO");
      expect(openLive.feedBadgeLabel).toBe("COTIZACIONES EN VIVO (AUTO-SYNC 5s)");
      expect(openLive.bannerMode).toBe("none");
      expect(openLive.showGapData).toBe(true);

      const openDelayed = deriveMarketVisualState({
        isOpen: true,
        dataFreshness: "DELAYED",
        hasRealQuotes: true,
      });
      expect(openDelayed.kind).toBe("MARKET_OPEN_DELAYED");
      expect(openDelayed.sessionBadgeLabel).toBe("MERCADO ABIERTO");
      expect(openDelayed.feedBadgeLabel).toBe("COTIZACIONES DEMORADAS (AUTO-SYNC 5s)");
      expect(openDelayed.bannerMode).toBe("delayed");
      expect(openDelayed.showGapData).toBe(true);
    });

    it("returns SYNCING while initial freshness has not arrived yet", () => {
      const state = deriveMarketVisualState({
        isOpen: false,
        dataFreshness: undefined,
        isDegraded: false,
        isOffline: false,
      });
      expect(state.kind).toBe("SYNCING");
      expect(state.feedBadgeLabel).toBe("SINCRONIZANDO COTIZACIONES...");
      expect(state.bannerMode).toBe("none");
      expect(state.showGapData).toBe(false);
    });
  });

  describe("deriveQuoteRowBadge", () => {
    it("labels a closed bond without a real source as NO_REAL_PRICE, never CLOSED (Criterion 7)", () => {
      expect(
        deriveQuoteRowBadge({
          sessionState: "CLOSED",
          dataSource: "CACHE_FALLBACK",
          dataFreshness: "STALE",
          lastRealUpdateAt: null,
          isMarketClosed: true,
        }),
      ).toBe("NO_REAL_PRICE");

      expect(
        deriveQuoteRowBadge({
          sessionState: "CLOSED",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "LIVE",
          lastRealUpdateAt: null,
          isMarketClosed: true,
        }),
      ).toBe("NO_REAL_PRICE");
    });

    it("labels a closed real quote as STALE when freshness is STALE, never CLOSED", () => {
      expect(
        deriveQuoteRowBadge({
          sessionState: "CLOSED",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "STALE",
          lastRealUpdateAt: "2026-12-26T21:00:00Z",
          isMarketClosed: true,
        }),
      ).toBe("STALE");
    });

    it("labels a closed real quote as CLOSED for LIVE and DELAYED without Demorado", () => {
      expect(
        deriveQuoteRowBadge({
          sessionState: "CLOSED",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "LIVE",
          lastRealUpdateAt: "2026-12-26T21:25:00Z",
          isMarketClosed: true,
        }),
      ).toBe("CLOSED");

      expect(
        deriveQuoteRowBadge({
          sessionState: "CLOSED",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "DELAYED",
          lastRealUpdateAt: "2026-12-26T21:25:00Z",
          isMarketClosed: true,
        }),
      ).toBe("CLOSED");
    });

    it("labels an open delayed quote as DELAYED and open live quote as null", () => {
      expect(
        deriveQuoteRowBadge({
          sessionState: "CORE",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "DELAYED",
          lastRealUpdateAt: "2026-12-26T15:00:00Z",
          isMarketClosed: false,
        }),
      ).toBe("DELAYED");

      expect(
        deriveQuoteRowBadge({
          sessionState: "CORE",
          dataSource: "YAHOO_LIVE",
          dataFreshness: "LIVE",
          lastRealUpdateAt: "2026-12-26T15:00:00Z",
          isMarketClosed: false,
        }),
      ).toBeNull();
    });
  });

  describe("getCedearGapReasonLabel", () => {
    it("maps all 10 backend reasons and returns a generic fallback for unknown reasons", () => {
      expect(getCedearGapReasonLabel("BYMA_MARKET_OPEN")).toBe("En rueda");
      expect(getCedearGapReasonLabel("UNCONFIRMED_RATIO")).toBe("Ratio sin confirmar");
      expect(getCedearGapReasonLabel("NO_REAL_BYMA_CLOSE")).toBe("Sin cierre BYMA real");
      expect(getCedearGapReasonLabel("STALE_BYMA_CLOSE")).toBe("Cierre BYMA vencido");
      expect(getCedearGapReasonLabel("NO_REAL_CCL")).toBe("Sin CCL real");
      expect(getCedearGapReasonLabel("STALE_CCL")).toBe("CCL desactualizado");
      expect(getCedearGapReasonLabel("NO_US_PRICE")).toBe("Sin precio US");
      expect(getCedearGapReasonLabel("US_PRICE_NOT_AFTER_BYMA_CLOSE")).toBe(
        "Sin precio US post-cierre",
      );
      expect(getCedearGapReasonLabel("STALE_US_PRICE")).toBe("Precio US vencido");
      expect(getCedearGapReasonLabel("RATIO_SUSPECT")).toBe("Revisar ratio");
      expect(getCedearGapReasonLabel("UNKNOWN_FUTURE_REASON")).toBe("Brecha no disponible");
      expect(getCedearGapReasonLabel(null)).toBe("Brecha no disponible");
    });
  });

  describe("timezone-independent Argentina and ET formatting", () => {
    it("compares BYMA close date against today in Argentina timezone (ART)", () => {
      // 2026-12-27T01:30:00Z is 2026-12-26 22:30 ART (still Dec 26 in Argentina)
      const nowUtc = new Date("2026-12-27T01:30:00Z");
      // 2026-12-26T21:00:00Z is 2026-12-26 18:00 ART -> same ART day -> null
      expect(formatBymaCloseDateIfNotToday("2026-12-26T21:00:00Z", nowUtc)).toBeNull();
      // 2026-12-24T18:00:00Z is 2026-12-24 15:00 ART -> different ART day -> "24/12"
      expect(formatBymaCloseDateIfNotToday("2026-12-24T18:00:00Z", nowUtc)).toBe("24/12");
    });

    it("formats US price session and time with explicit ET timezone", () => {
      // 2026-12-27T00:55:00Z -> 19:55 EST (ET)
      expect(formatUsSessionTime("POST_MARKET", "2026-12-27T00:55:00Z")).toBe("Post 19:55 ET");
      // 2026-12-28T13:30:00Z -> 08:30 EST (ET)
      expect(formatUsSessionTime("PRE_MARKET", "2026-12-28T13:30:00Z")).toBe("Pre 08:30 ET");
      // 2026-12-28T20:45:00Z -> 15:45 EST (ET)
      expect(formatUsSessionTime("CORE", "2026-12-28T20:45:00Z")).toBe("Rueda US 15:45 ET");
      // 2026-12-27T05:05:00Z -> 00:05 EST (never 24:05)
      expect(formatUsSessionTime("POST_MARKET", "2026-12-27T05:05:00Z")).toBe("Post 00:05 ET");
    });
  });
});
