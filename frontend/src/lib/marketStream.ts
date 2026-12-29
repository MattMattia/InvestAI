/**
 * Pure helpers for the /ws/market client protocol (L-07, T-1.2.12; extended in L-09).
 * Mirrors backend/app/infrastructure/realtime/ws_frames.py and ws_market.py.
 */

import type { LiveMarketFeedPayload } from "@/services/marketService";
import type {
  CedearOvernightGap,
  DataFreshness,
  MarketCalendarId,
  MarketDataFreshness,
  MarketQuote,
  MarketSessionSummary,
  SessionState,
} from "@/types/api";

export const WS_MARKET_PATH = "/ws/market";
export const WS_WATCHDOG_TIMEOUT_MS = 45_000;
export const WS_RENEW_BEFORE_EXP_MS = 60_000;
export const WS_MIN_RENEW_DELAY_MS = 5_000;
export const WS_MAX_BACKOFF_MS = 30_000;
export const WS_RATE_LIMIT_MIN_MS = 60_000;
export const WS_RATE_LIMIT_MAX_MS = 120_000;

const VALID_MARKET_CALENDARS = new Set<MarketCalendarId>([
  "BYMA_EQUITY",
  "BYMA_FIXED_INCOME",
  "US_EQUITIES_23X5",
  "CRYPTO_24X7",
]);

const VALID_SESSION_STATES = new Set<SessionState>([
  "CORE",
  "PRE_MARKET",
  "POST_MARKET",
  "OVERNIGHT",
  "MAINTENANCE",
  "CLOSED",
  "CONTINUOUS_24X7",
]);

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
  high_price?: number;
  low_price?: number;
  volume_shares?: number;
}

export interface MarketSnapshotFrameData {
  generated_at: string;
  real_prices: Record<string, WsRealPriceEntry>;
  quotes: Record<string, WsSnapshotQuoteEntry>;
  fx: { ccl: number; mep: number };
  freshness: MarketDataFreshness;
  cedear_gaps?: Record<string, CedearOvernightGap | null>;
  sessions?: Partial<Record<MarketCalendarId, MarketSessionSummary>>;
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

export function isMarketCalendarId(value: unknown): value is MarketCalendarId {
  return typeof value === "string" && VALID_MARKET_CALENDARS.has(value as MarketCalendarId);
}

export function isSessionState(value: unknown): value is SessionState {
  return typeof value === "string" && VALID_SESSION_STATES.has(value as SessionState);
}

function parseOptionalNullableFiniteNumber(
  value: unknown,
): { ok: true; value: number | null } | { ok: false } {
  if (value === null || value === undefined) {
    return { ok: true, value: null };
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return { ok: true, value };
  }
  return { ok: false };
}

function parseOptionalNullableString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/**
 * Validates and sanitizes an untrusted CedearOvernightGap payload from REST or WS.
 * Returns `null` when explicitly null, `CedearOvernightGap` when valid, or `undefined`
 * when malformed so the caller can discard the single invalid field safely.
 */
export function sanitizeCedearOvernightGap(raw: unknown): CedearOvernightGap | null | undefined {
  if (raw === null) {
    return null;
  }
  if (!isRecord(raw)) {
    return undefined;
  }
  if (!isSessionState(raw.us_current_session)) {
    return undefined;
  }
  if (typeof raw.overnight_source_available !== "boolean") {
    return undefined;
  }

  const ratio = parseOptionalNullableFiniteNumber(raw.ratio);
  const theoreticalPrice = parseOptionalNullableFiniteNumber(raw.theoretical_price_ars);
  const gapNominal = parseOptionalNullableFiniteNumber(raw.gap_nominal_ars);
  const gapPct = parseOptionalNullableFiniteNumber(raw.gap_pct);
  const bymaClose = parseOptionalNullableFiniteNumber(raw.byma_close_ars);
  const usPrice = parseOptionalNullableFiniteNumber(raw.us_price_usd);
  const cclRate = parseOptionalNullableFiniteNumber(raw.ccl_rate);

  if (
    !ratio.ok ||
    !theoreticalPrice.ok ||
    !gapNominal.ok ||
    !gapPct.ok ||
    !bymaClose.ok ||
    !usPrice.ok ||
    !cclRate.ok
  ) {
    return undefined;
  }

  // Reject inconsistent payloads claiming a percentage gap without a theoretical price.
  if (gapPct.value !== null && theoreticalPrice.value === null) {
    return undefined;
  }

  const usPriceSession =
    raw.us_price_session === null || raw.us_price_session === undefined
      ? null
      : isSessionState(raw.us_price_session)
        ? raw.us_price_session
        : null;

  return {
    ...(typeof raw.ticker === "string" && raw.ticker.trim()
      ? { ticker: raw.ticker.trim().toUpperCase() }
      : {}),
    ...(raw.underlying_ticker !== undefined
      ? { underlying_ticker: parseOptionalNullableString(raw.underlying_ticker) }
      : {}),
    ratio: ratio.value,
    theoretical_price_ars: theoreticalPrice.value,
    gap_nominal_ars: gapNominal.value,
    gap_pct: gapPct.value,
    byma_close_ars: bymaClose.value,
    byma_close_at: parseOptionalNullableString(raw.byma_close_at),
    us_price_usd: usPrice.value,
    us_price_at: parseOptionalNullableString(raw.us_price_at),
    us_price_session: usPriceSession,
    us_current_session: raw.us_current_session,
    ccl_rate: cclRate.value,
    ccl_observed_at: parseOptionalNullableString(raw.ccl_observed_at),
    ...(raw.ccl_source !== undefined
      ? { ccl_source: parseOptionalNullableString(raw.ccl_source) }
      : {}),
    overnight_source_available: raw.overnight_source_available,
    gap_reason: parseOptionalNullableString(raw.gap_reason),
    informational_only: typeof raw.informational_only === "boolean" ? raw.informational_only : true,
    ...(typeof raw.theoretical_currency === "string"
      ? { theoretical_currency: raw.theoretical_currency }
      : {}),
    ...(typeof raw.us_currency === "string" ? { us_currency: raw.us_currency } : {}),
  };
}

/**
 * Validates a sessions summary map from REST or WS, discarding invalid calendar entries
 * individually without failing the surrounding payload.
 */
export function parseSessionsMap(
  raw: unknown,
): Partial<Record<MarketCalendarId, MarketSessionSummary>> | undefined {
  if (!isRecord(raw)) {
    return undefined;
  }
  const result: Partial<Record<MarketCalendarId, MarketSessionSummary>> = {};
  let count = 0;
  for (const [key, value] of Object.entries(raw)) {
    if (!isMarketCalendarId(key) || !isRecord(value)) {
      continue;
    }
    if (!isSessionState(value.state) || typeof value.is_trading_active !== "boolean") {
      continue;
    }
    result[key] = {
      state: value.state,
      is_trading_active: value.is_trading_active,
    };
    count += 1;
  }
  return count > 0 ? result : undefined;
}

function sanitizeWsQuotesMap(raw: Record<string, unknown>): Record<string, WsSnapshotQuoteEntry> {
  const sanitized: Record<string, WsSnapshotQuoteEntry> = {};
  for (const [ticker, value] of Object.entries(raw)) {
    if (!isRecord(value)) {
      continue;
    }
    const basePrice = Number(value.base_price);
    const entry: WsSnapshotQuoteEntry = {
      base_price: Number.isFinite(basePrice) ? basePrice : 0,
      ...(typeof value.name === "string" ? { name: value.name } : {}),
      ...(typeof value.asset_type === "string"
        ? { asset_type: value.asset_type as MarketQuote["asset_type"] }
        : {}),
      ...(value.currency === "ARS" || value.currency === "USD" ? { currency: value.currency } : {}),
      ...(typeof value.open_price === "number" && Number.isFinite(value.open_price)
        ? { open_price: value.open_price }
        : {}),
      ...(typeof value.previous_close === "number" && Number.isFinite(value.previous_close)
        ? { previous_close: value.previous_close }
        : {}),
      ...(typeof value.high_price === "number" &&
      Number.isFinite(value.high_price) &&
      value.high_price > 0
        ? { high_price: value.high_price }
        : {}),
      ...(typeof value.low_price === "number" &&
      Number.isFinite(value.low_price) &&
      value.low_price > 0
        ? { low_price: value.low_price }
        : {}),
      ...(typeof value.volume_shares === "number" &&
      Number.isFinite(value.volume_shares) &&
      value.volume_shares >= 0
        ? { volume_shares: value.volume_shares }
        : {}),
    };
    sanitized[ticker] = entry;
  }
  return sanitized;
}

function parseCedearGapsMap(raw: unknown): Record<string, CedearOvernightGap | null> | undefined {
  if (!isRecord(raw)) {
    return undefined;
  }
  const result: Record<string, CedearOvernightGap | null> = {};
  let count = 0;
  for (const [ticker, rawGap] of Object.entries(raw)) {
    const cleanTicker = ticker.trim().toUpperCase();
    if (!cleanTicker) continue;
    const sanitized = sanitizeCedearOvernightGap(rawGap);
    if (sanitized !== undefined) {
      result[cleanTicker] = sanitized;
      count += 1;
    }
  }
  return count > 0 ? result : undefined;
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
    const cedearGaps = parseCedearGapsMap(data.cedear_gaps);
    const sessions = parseSessionsMap(data.sessions);
    return {
      type: "market.snapshot",
      data: {
        generated_at: data.generated_at,
        received_at: Date.now(),
        real_prices: data.real_prices as Record<string, WsRealPriceEntry>,
        quotes: sanitizeWsQuotesMap(data.quotes),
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
        ...(cedearGaps ? { cedear_gaps: cedearGaps } : {}),
        ...(sessions ? { sessions } : {}),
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

function compareObservedAt(
  candidateIso: string | null | undefined,
  prevIso: string | null | undefined,
): "newer" | "same" | "older" {
  if (!candidateIso) return "older";
  const candidateMs = Date.parse(candidateIso);
  if (Number.isNaN(candidateMs)) return "older";
  if (!prevIso) return "newer";
  const prevMs = Date.parse(prevIso);
  if (Number.isNaN(prevMs)) return "newer";
  if (candidateMs > prevMs) return "newer";
  if (candidateMs === prevMs) return "same";
  return "older";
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

function resolveOptionalRangeAndVolume(
  quote: MarketQuote,
  snapQuote: WsSnapshotQuoteEntry,
  effectivePrice: number,
  updateLocalRange: boolean,
): Pick<MarketQuote, "high_price" | "low_price" | "volume_shares" | "volume_amount"> {
  const hasSnapHigh =
    typeof snapQuote.high_price === "number" &&
    Number.isFinite(snapQuote.high_price) &&
    snapQuote.high_price > 0;
  const hasSnapLow =
    typeof snapQuote.low_price === "number" &&
    Number.isFinite(snapQuote.low_price) &&
    snapQuote.low_price > 0;
  const hasSnapVolume =
    typeof snapQuote.volume_shares === "number" &&
    Number.isFinite(snapQuote.volume_shares) &&
    snapQuote.volume_shares >= 0;

  const highPrice = hasSnapHigh
    ? snapQuote.high_price
    : updateLocalRange
      ? Math.max(quote.high_price ?? effectivePrice, effectivePrice)
      : quote.high_price;

  const lowPrice = hasSnapLow
    ? snapQuote.low_price
    : updateLocalRange
      ? quote.low_price !== undefined && quote.low_price > 0
        ? Math.min(quote.low_price, effectivePrice)
        : effectivePrice
      : quote.low_price;

  const volumeShares = hasSnapVolume ? snapQuote.volume_shares : quote.volume_shares;
  const volumeAmount = hasSnapVolume
    ? Number((effectivePrice * (snapQuote.volume_shares as number)).toFixed(2))
    : quote.volume_amount;

  return {
    high_price: highPrice,
    low_price: lowPrice,
    ...(volumeShares !== undefined ? { volume_shares: volumeShares } : {}),
    ...(volumeAmount !== undefined ? { volume_amount: volumeAmount } : {}),
  };
}

/**
 * Merges a partial WebSocket market snapshot over an existing REST feed payload.
 * Never replaces the full universe: tickers absent from the snapshot stay intact,
 * per-quote price updates only when observed_at advances, and sessions / cedear_gaps
 * always apply even when no new BYMA price arrived.
 */
export function mergeMarketSnapshot(
  prev: LiveMarketFeedPayload,
  snapshot: MarketSnapshotFrameData,
): LiveMarketFeedPayload {
  const mergedQuotes = prev.quotes.map((quote) => {
    const snapQuote = snapshot.quotes[quote.ticker];
    const realPrice = snapshot.real_prices[quote.ticker];
    const observedAt = realPrice?.observed_at;
    const recency = compareObservedAt(observedAt, quote.last_real_update_at);

    let nextQuote: MarketQuote = quote;

    if (snapQuote && recency === "newer") {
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

      const rangeAndVolume = resolveOptionalRangeAndVolume(quote, snapQuote, lastPrice, true);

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

      nextQuote = {
        ...quote,
        last_price: lastPrice,
        previous_close: previousClose,
        change_nominal: changeNominal,
        change_pct: changePct,
        ...rangeAndVolume,
        updated_at: snapshot.generated_at,
        last_real_update_at: observedAt as string,
        data_freshness: quoteFreshness,
        ...(nextSource ? { data_source: nextSource } : {}),
      };
    } else if (snapQuote && recency === "same") {
      // Do not alter last_price or price timestamps; still adopt valid intraday range/volume fields.
      const hasRangeOrVol =
        (typeof snapQuote.high_price === "number" && snapQuote.high_price > 0) ||
        (typeof snapQuote.low_price === "number" && snapQuote.low_price > 0) ||
        (typeof snapQuote.volume_shares === "number" && snapQuote.volume_shares >= 0);
      nextQuote = {
        ...quote,
        // An outage marks every preserved row STALE: the same price may still be current.
        data_freshness: computeQuoteFreshness(
          snapshot.generated_at,
          observedAt as string,
          snapshot.freshness.delayed_after_seconds,
          snapshot.freshness.stale_after_seconds,
        ),
        ...(hasRangeOrVol
          ? resolveOptionalRangeAndVolume(quote, snapQuote, quote.last_price, false)
          : {}),
      };
    }

    // Sessions apply to any quote with a known market_calendar even without a new price.
    if (snapshot.sessions && nextQuote.market_calendar) {
      const sessionInfo = snapshot.sessions[nextQuote.market_calendar];
      if (sessionInfo) {
        nextQuote = {
          ...nextQuote,
          session_state: sessionInfo.state,
          market_open: sessionInfo.is_trading_active,
        };
      }
    }

    // CEDEAR overnight gaps always replace the prior value (including when gap_pct is null).
    if (
      snapshot.cedear_gaps &&
      nextQuote.asset_type === "CEDEAR" &&
      Object.keys(snapshot.cedear_gaps).includes(nextQuote.ticker)
    ) {
      nextQuote = {
        ...nextQuote,
        overnight_gap: snapshot.cedear_gaps[nextQuote.ticker],
      };
    }

    return nextQuote;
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

  const mergedSessions = snapshot.sessions
    ? { ...(prev.sessions ?? {}), ...snapshot.sessions }
    : prev.sessions;
  const nextIsMarketOpen =
    snapshot.sessions?.BYMA_EQUITY !== undefined
      ? snapshot.sessions.BYMA_EQUITY.is_trading_active
      : prev.is_market_open;

  return {
    ...prev,
    is_degraded: false,
    quotes: mergedQuotes,
    data_source: deriveRootDataSource(mergedQuotes, prev.data_source),
    ccl_rate: cclRate,
    mep_rate: mepRate,
    updated_at: maxIsoTimestamp(prev.updated_at, snapshot.generated_at),
    ...(nextIsMarketOpen !== undefined ? { is_market_open: nextIsMarketOpen } : {}),
    ...(mergedSessions ? { sessions: mergedSessions } : {}),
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
