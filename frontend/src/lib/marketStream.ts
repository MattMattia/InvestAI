/**
 * Pure helpers for the /ws/market client protocol (L-07, T-1.2.12).
 * Mirrors backend/app/infrastructure/realtime/ws_frames.py and ws_market.py.
 */

import type { LiveMarketFeedPayload } from "@/services/marketService";
import type { DataFreshness, MarketDataFreshness, MarketQuote } from "@/types/api";

export const WS_MARKET_PATH = "/ws/market";
export const WS_WATCHDOG_TIMEOUT_MS = 45_000;
export const WS_RENEW_BEFORE_EXP_MS = 60_000;
export const WS_MIN_RENEW_DELAY_MS = 5_000;
export const WS_MAX_BACKOFF_MS = 30_000;
export const WS_RATE_LIMIT_MIN_MS = 60_000;
export const WS_RATE_LIMIT_MAX_MS = 120_000;

export interface WsRealPriceEntry {
  price?: number;
  previous_close?: number;
  source?: string;
  observed_at?: string;
}

export interface WsSnapshotQuoteEntry {
  name?: string;
  asset_type?: MarketQuote["asset_type"];
  currency?: "ARS" | "USD";
  base_price: number;
  open_price?: number;
  previous_close?: number;
}

export interface MarketSnapshotFrameData {
  generated_at: string;
  real_prices: Record<string, WsRealPriceEntry>;
  quotes: Record<string, WsSnapshotQuoteEntry>;
  fx: { ccl: number; mep: number };
  freshness: MarketDataFreshness;
  /** Client time (ms) when the frame arrived. */
  received_at: number;
}

export type ParsedWsFrame =
  | { type: "auth.ok"; exp: string }
  | { type: "ping" }
  | { type: "error"; code: string }
  | { type: "market.snapshot"; data: MarketSnapshotFrameData };

export type WsCloseAction = "refresh_and_retry" | "stop" | "backoff" | "rate_limit_retry";

export function buildMarketWsUrl(): string {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${WS_MARKET_PATH}`;
}

function isDataFreshness(value: unknown): value is DataFreshness {
  return value === "LIVE" || value === "DELAYED" || value === "STALE";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function parseWsFrame(raw: unknown): ParsedWsFrame | null {
  if (typeof raw !== "string") return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(parsed) || parsed.v !== 1 || typeof parsed.type !== "string") {
    return null;
  }

  const data = isRecord(parsed.data) ? parsed.data : {};
  if (parsed.type === "auth.ok" && typeof data.exp === "string") {
    return { type: "auth.ok", exp: data.exp };
  }
  if (parsed.type === "ping") {
    return { type: "ping" };
  }
  if (parsed.type === "error" && typeof data.code === "string") {
    return { type: "error", code: data.code };
  }
  if (parsed.type === "market.snapshot") {
    if (
      typeof data.generated_at !== "string" ||
      !isRecord(data.quotes) ||
      !isRecord(data.real_prices) ||
      !isRecord(data.fx) ||
      !isRecord(data.freshness)
    ) {
      return null;
    }
    const freshness = data.freshness;
    if (
      !isDataFreshness(freshness.data_freshness) ||
      !isDataFreshness(freshness.fx_data_freshness)
    ) {
      return null;
    }
    return {
      type: "market.snapshot",
      data: {
        generated_at: data.generated_at,
        received_at: Date.now(),
        real_prices: data.real_prices as Record<string, WsRealPriceEntry>,
        quotes: data.quotes as Record<string, WsSnapshotQuoteEntry>,
        fx: {
          ccl: Number(data.fx.ccl),
          mep: Number(data.fx.mep),
        },
        freshness: {
          data_freshness: freshness.data_freshness,
          last_real_update_at:
            typeof freshness.last_real_update_at === "string"
              ? freshness.last_real_update_at
              : null,
          stale_after_seconds:
            typeof freshness.stale_after_seconds === "number" ? freshness.stale_after_seconds : 600,
          delayed_after_seconds:
            typeof freshness.delayed_after_seconds === "number"
              ? freshness.delayed_after_seconds
              : 90,
          age_seconds: typeof freshness.age_seconds === "number" ? freshness.age_seconds : null,
          fx_data_freshness: freshness.fx_data_freshness,
          fx_last_real_update_at:
            typeof freshness.fx_last_real_update_at === "string"
              ? freshness.fx_last_real_update_at
              : null,
        },
      },
    };
  }

  return null;
}

export function classifyCloseCode(code: number, reason: string): WsCloseAction {
  if (code === 4401) {
    return "refresh_and_retry";
  }
  if (code === 4403 || code === 1009) {
    return "stop";
  }
  if (code === 1008) {
    return reason === "SLOW_CONSUMER" ? "backoff" : "stop";
  }
  if (code === 4429) {
    return "rate_limit_retry";
  }
  return "backoff";
}

export function computeBackoffMs(attempt: number, rng: () => number = Math.random): number {
  const cap = Math.min(WS_MAX_BACKOFF_MS, 1000 * 2 ** Math.max(0, attempt));
  return rng() * cap;
}

export function computeRateLimitRetryMs(rng: () => number = Math.random): number {
  return WS_RATE_LIMIT_MIN_MS + rng() * (WS_RATE_LIMIT_MAX_MS - WS_RATE_LIMIT_MIN_MS);
}

export function isNewerSnapshot(candidateIso: string, previousIso: string | null): boolean {
  if (!previousIso) return true;
  const candidateMs = Date.parse(candidateIso);
  const previousMs = Date.parse(previousIso);
  if (Number.isNaN(candidateMs)) return false;
  if (Number.isNaN(previousMs)) return true;
  return candidateMs > previousMs;
}

export function isRealFeedPayload(
  payload: LiveMarketFeedPayload | undefined,
): payload is LiveMarketFeedPayload {
  return Boolean(
    payload &&
      payload.data_source !== "CACHE_FALLBACK" &&
      payload.quotes.some((q) => q.data_source !== "CACHE_FALLBACK"),
  );
}

function isAtLeastAsRecent(
  candidateIso: string | null | undefined,
  prevIso: string | null | undefined,
): boolean {
  if (!candidateIso) return false;
  const candidateMs = Date.parse(candidateIso);
  if (Number.isNaN(candidateMs)) return false;
  if (!prevIso) return true;
  const prevMs = Date.parse(prevIso);
  if (Number.isNaN(prevMs)) return true;
  return candidateMs >= prevMs;
}

function maxIsoTimestamp(a: string, b: string): string {
  const aMs = Date.parse(a);
  const bMs = Date.parse(b);
  if (Number.isNaN(aMs)) return b;
  if (Number.isNaN(bMs)) return a;
  return aMs >= bMs ? a : b;
}

function computeQuoteFreshness(
  generatedAtIso: string,
  observedAtIso: string,
  delayedAfterSeconds: number,
  staleAfterSeconds: number,
): DataFreshness {
  const generatedMs = Date.parse(generatedAtIso);
  const observedMs = Date.parse(observedAtIso);
  if (Number.isNaN(generatedMs) || Number.isNaN(observedMs)) {
    return "STALE";
  }
  const ageSeconds = Math.max(0, (generatedMs - observedMs) / 1000);
  if (ageSeconds <= delayedAfterSeconds) {
    return "LIVE";
  }
  if (ageSeconds <= staleAfterSeconds) {
    return "DELAYED";
  }
  return "STALE";
}

function deriveRootDataSource(quotes: MarketQuote[], prevRootSource: string): string {
  const realSources = new Set(
    quotes
      .map((q) => q.data_source)
      .filter((source): source is string => Boolean(source) && source !== "CACHE_FALLBACK"),
  );
  if (realSources.size > 1) {
    return "MULTI_SOURCE_LIVE";
  }
  if (realSources.size === 1) {
    return Array.from(realSources)[0];
  }
  // Preserve legacy mocks that omit per-quote data_source while declaring a live root source.
  if (quotes.some((q) => q.data_source === undefined) && prevRootSource !== "CACHE_FALLBACK") {
    return prevRootSource;
  }
  return "CACHE_FALLBACK";
}

/**
 * Merges a partial WebSocket market snapshot over an existing REST feed payload.
 * Never replaces the full universe: tickers absent from the snapshot stay intact,
 * and per-quote / FX / root freshness updates only when observed timestamps do not regress.
 */
export function mergeMarketSnapshot(
  prev: LiveMarketFeedPayload,
  snapshot: MarketSnapshotFrameData,
): LiveMarketFeedPayload {
  const mergedQuotes = prev.quotes.map((quote) => {
    const snapQuote = snapshot.quotes[quote.ticker];
    const realPrice = snapshot.real_prices[quote.ticker];
    const observedAt = realPrice?.observed_at;
    if (!snapQuote || !isAtLeastAsRecent(observedAt, quote.last_real_update_at)) {
      return quote;
    }

    const basePrice = Number(snapQuote.base_price);
    const lastPrice = Number.isFinite(basePrice) && basePrice > 0 ? basePrice : quote.last_price;
    const snapPrevClose = Number(snapQuote.previous_close);
    const previousClose =
      Number.isFinite(snapPrevClose) && snapPrevClose > 0
        ? snapPrevClose
        : (quote.previous_close ?? lastPrice);
    const changeNominal = Number((lastPrice - previousClose).toFixed(2));
    const changePct =
      previousClose > 0 ? Number(((changeNominal / previousClose) * 100).toFixed(2)) : 0;
    const highPrice = Math.max(quote.high_price ?? lastPrice, lastPrice);
    const lowPrice =
      quote.low_price !== undefined && quote.low_price > 0
        ? Math.min(quote.low_price, lastPrice)
        : lastPrice;

    const quoteFreshness = computeQuoteFreshness(
      snapshot.generated_at,
      observedAt as string,
      snapshot.freshness.delayed_after_seconds,
      snapshot.freshness.stale_after_seconds,
    );
    const nextSource =
      typeof realPrice?.source === "string" && realPrice.source.trim()
        ? realPrice.source.trim()
        : quote.data_source;

    return {
      ...quote,
      last_price: lastPrice,
      previous_close: previousClose,
      change_nominal: changeNominal,
      change_pct: changePct,
      high_price: highPrice,
      low_price: lowPrice,
      updated_at: snapshot.generated_at,
      last_real_update_at: observedAt as string,
      data_freshness: quoteFreshness,
      ...(nextSource ? { data_source: nextSource } : {}),
    };
  });

  const shouldUpdateFx = isAtLeastAsRecent(
    snapshot.freshness.fx_last_real_update_at,
    prev.fx_last_real_update_at,
  );
  const cclRate = shouldUpdateFx
    ? Number.isFinite(snapshot.fx.ccl) && snapshot.fx.ccl > 0
      ? snapshot.fx.ccl
      : null
    : prev.ccl_rate;
  const mepRate = shouldUpdateFx
    ? Number.isFinite(snapshot.fx.mep) && snapshot.fx.mep > 0
      ? snapshot.fx.mep
      : null
    : prev.mep_rate;

  const shouldUpdateRootFreshness = isAtLeastAsRecent(
    snapshot.freshness.last_real_update_at,
    prev.last_real_update_at,
  );

  return {
    ...prev,
    is_degraded: false,
    quotes: mergedQuotes,
    data_source: deriveRootDataSource(mergedQuotes, prev.data_source),
    ccl_rate: cclRate,
    mep_rate: mepRate,
    updated_at: maxIsoTimestamp(prev.updated_at, snapshot.generated_at),
    ...(shouldUpdateRootFreshness
      ? {
          data_freshness: snapshot.freshness.data_freshness,
          last_real_update_at: snapshot.freshness.last_real_update_at,
          stale_after_seconds: snapshot.freshness.stale_after_seconds,
          delayed_after_seconds: snapshot.freshness.delayed_after_seconds,
          age_seconds: snapshot.freshness.age_seconds,
          received_at: snapshot.received_at,
        }
      : {}),
    ...(shouldUpdateFx
      ? {
          fx_data_freshness: snapshot.freshness.fx_data_freshness,
          fx_last_real_update_at: snapshot.freshness.fx_last_real_update_at,
        }
      : {}),
  };
}

/** Reads the `exp` claim (ms) from a JWT without verifying signature (routing hint only). */
export function decodeJwtExpMs(token: string | null): number | null {
  if (!token) return null;
  const parts = token.split(".");
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, "=");
    const payload = JSON.parse(atob(padded)) as { exp?: unknown };
    return typeof payload.exp === "number" && Number.isFinite(payload.exp)
      ? payload.exp * 1000
      : null;
  } catch {
    return null;
  }
}
