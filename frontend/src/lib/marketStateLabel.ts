/**
 * Pure presentation helpers for BYMA market session state, source availability,
 * CEDEAR overnight gap reason labels, and timezone-explicit timestamps (L-09, Spec 03).
 */

import type { CedearGapReason, CedearOvernightGap, DataFreshness, SessionState } from "@/types/api";

export type MarketVisualStateKind =
  | "SOURCE_UNAVAILABLE"
  | "MARKET_CLOSED_HEALTHY"
  | "MARKET_OPEN_LIVE"
  | "MARKET_OPEN_DELAYED"
  | "SYNCING";

export type MarketFeedTone = "live" | "delayed" | "danger" | "neutral";
export type MarketBannerMode = "none" | "delayed" | "source_unavailable";

export interface MarketVisualStateInput {
  isOpen: boolean;
  dataFreshness?: DataFreshness;
  isDegraded?: boolean;
  isOffline?: boolean;
  /** False when a loaded feed has zero real quotes (only CACHE_FALLBACK/null timestamps). */
  hasRealQuotes?: boolean;
}

export interface MarketVisualState {
  kind: MarketVisualStateKind;
  sessionBadgeLabel: "MERCADO ABIERTO" | "MERCADO CERRADO";
  sessionTone: "open" | "closed";
  feedBadgeLabel: string;
  feedTone: MarketFeedTone;
  bannerMode: MarketBannerMode;
  showGapData: boolean;
  footerFreshnessLabel: string;
}

/**
 * Derives the unified visual state shared by MarketStatusBar, DataFreshnessBanner,
 * and QuotesTable. Source outage is always evaluated before closed-market status.
 */
export function deriveMarketVisualState(input: MarketVisualStateInput): MarketVisualState {
  const { isOpen, dataFreshness, isDegraded = false, isOffline = false, hasRealQuotes } = input;
  const sessionBadgeLabel = isOpen ? "MERCADO ABIERTO" : "MERCADO CERRADO";
  const sessionTone = isOpen ? "open" : "closed";

  const isSourceUnavailable =
    isOffline ||
    isDegraded ||
    dataFreshness === "STALE" ||
    (dataFreshness !== undefined && hasRealQuotes === false);

  if (isSourceUnavailable) {
    return {
      kind: "SOURCE_UNAVAILABLE",
      sessionBadgeLabel,
      sessionTone,
      feedBadgeLabel: "FUENTE NO DISPONIBLE",
      feedTone: "danger",
      bannerMode: "source_unavailable",
      showGapData: false,
      footerFreshnessLabel: "Fuente de cotizaciones no disponible",
    };
  }

  if (dataFreshness === undefined) {
    return {
      kind: "SYNCING",
      sessionBadgeLabel,
      sessionTone,
      feedBadgeLabel: "SINCRONIZANDO COTIZACIONES...",
      feedTone: "neutral",
      bannerMode: "none",
      showGapData: false,
      footerFreshnessLabel: "Precios en ARS / USD",
    };
  }

  if (!isOpen) {
    return {
      kind: "MARKET_CLOSED_HEALTHY",
      sessionBadgeLabel: "MERCADO CERRADO",
      sessionTone: "closed",
      feedBadgeLabel: "ÚLTIMO CIERRE VERIFICADO",
      feedTone: "neutral",
      bannerMode: "none",
      showGapData: true,
      footerFreshnessLabel: "Precios de último cierre BYMA (ARS / USD)",
    };
  }

  if (dataFreshness === "DELAYED") {
    return {
      kind: "MARKET_OPEN_DELAYED",
      sessionBadgeLabel: "MERCADO ABIERTO",
      sessionTone: "open",
      feedBadgeLabel: "COTIZACIONES DEMORADAS (AUTO-SYNC 5s)",
      feedTone: "delayed",
      bannerMode: "delayed",
      showGapData: true,
      footerFreshnessLabel: "Precios en ARS / USD demorados",
    };
  }

  return {
    kind: "MARKET_OPEN_LIVE",
    sessionBadgeLabel: "MERCADO ABIERTO",
    sessionTone: "open",
    feedBadgeLabel: "COTIZACIONES EN VIVO (AUTO-SYNC 5s)",
    feedTone: "live",
    bannerMode: "none",
    showGapData: true,
    footerFreshnessLabel: "Precios en ARS / USD en vivo",
  };
}

export type QuoteRowBadgeKind = "NO_REAL_PRICE" | "STALE" | "CLOSED" | "DELAYED";

export interface QuoteRowBadgeInput {
  sessionState?: SessionState;
  dataSource?: string;
  dataFreshness?: DataFreshness;
  lastRealUpdateAt?: string | null;
  priceIsReal?: boolean;
  isMarketClosed?: boolean;
}

/**
 * Resolves the per-row freshness/session chip for QuotesTable.
 * Guarantees instruments without a real source (e.g. bonds on CACHE_FALLBACK) always show
 * NO_REAL_PRICE and are never confused with CLOSED.
 */
export function deriveQuoteRowBadge(input: QuoteRowBadgeInput): QuoteRowBadgeKind | null {
  const {
    sessionState,
    dataSource,
    dataFreshness,
    lastRealUpdateAt,
    priceIsReal,
    isMarketClosed = false,
  } = input;

  const hasNoRealPrice =
    priceIsReal === false || dataSource === "CACHE_FALLBACK" || lastRealUpdateAt === null;

  if (hasNoRealPrice) {
    return "NO_REAL_PRICE";
  }

  if (dataFreshness === "STALE") {
    return "STALE";
  }

  if (sessionState === "CLOSED") {
    return "CLOSED";
  }

  if (dataFreshness === "DELAYED" && !isMarketClosed) {
    return "DELAYED";
  }

  return null;
}

const CEDEAR_GAP_REASON_LABELS: ReadonlyMap<string, string> = new Map<CedearGapReason, string>([
  ["BYMA_MARKET_OPEN", "En rueda"],
  ["UNCONFIRMED_RATIO", "Ratio sin confirmar"],
  ["NO_REAL_BYMA_CLOSE", "Sin cierre BYMA real"],
  ["STALE_BYMA_CLOSE", "Cierre BYMA vencido"],
  ["NO_REAL_CCL", "Sin CCL real"],
  ["STALE_CCL", "CCL desactualizado"],
  ["NO_US_PRICE", "Sin precio US"],
  ["US_PRICE_NOT_AFTER_BYMA_CLOSE", "Sin precio US post-cierre"],
  ["STALE_US_PRICE", "Precio US vencido"],
  ["RATIO_SUSPECT", "Revisar ratio"],
]);

/**
 * Returns a concise neutral Spanish label for a backend CEDEAR gap reason.
 * Falls back safely to a generic message for any unrecognized reason string.
 */
export function getCedearGapReasonLabel(reason: string | null | undefined): string {
  if (!reason) {
    return "Brecha no disponible";
  }
  return CEDEAR_GAP_REASON_LABELS.get(reason) ?? "Brecha no disponible";
}

const US_PRICE_SESSION_LABELS: Partial<Record<SessionState, string>> = {
  PRE_MARKET: "Pre",
  CORE: "Rueda US",
  POST_MARKET: "Post",
};

const ART_TIMEZONE = "America/Argentina/Buenos_Aires";
const ET_TIMEZONE = "America/New_York";

function getArtDateKey(date: Date): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: ART_TIMEZONE,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(date);
  const year = parts.find((p) => p.type === "year")?.value ?? "";
  const month = parts.find((p) => p.type === "month")?.value ?? "";
  const day = parts.find((p) => p.type === "day")?.value ?? "";
  return `${year}-${month}-${day}`;
}

/**
 * Returns "DD/MM" in Argentina time (ART) when `bymaCloseAtIso` is not on today's ART date,
 * or null when it matches today in ART (or cannot be parsed).
 */
export function formatBymaCloseDateIfNotToday(
  bymaCloseAtIso: string | null | undefined,
  now: Date = new Date(),
): string | null {
  if (!bymaCloseAtIso) return null;
  const closeDate = new Date(bymaCloseAtIso);
  if (Number.isNaN(closeDate.getTime())) return null;

  if (getArtDateKey(closeDate) === getArtDateKey(now)) {
    return null;
  }

  const parts = new Intl.DateTimeFormat("es-AR", {
    timeZone: ART_TIMEZONE,
    day: "2-digit",
    month: "2-digit",
  }).formatToParts(closeDate);
  const day = parts.find((p) => p.type === "day")?.value;
  const month = parts.find((p) => p.type === "month")?.value;
  if (!day || !month) return null;
  return `${day}/${month}`;
}

/**
 * Formats the US underlying price session and timestamp explicitly in ET (`America/New_York`),
 * independent of the host computer timezone (e.g. "Post 19:55 ET").
 */
export function formatUsSessionTime(
  session: SessionState | null | undefined,
  usPriceAtIso: string | null | undefined,
): string | null {
  if (!usPriceAtIso) return null;
  const date = new Date(usPriceAtIso);
  if (Number.isNaN(date.getTime())) return null;

  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: ET_TIMEZONE,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const rawHour = parts.find((p) => p.type === "hour")?.value;
  const minute = parts.find((p) => p.type === "minute")?.value;
  if (!rawHour || !minute) return null;
  const hour = rawHour === "24" ? "00" : rawHour;
  const sessionLabel = session ? US_PRICE_SESSION_LABELS[session] : undefined;

  return sessionLabel ? `${sessionLabel} ${hour}:${minute} ET` : `${hour}:${minute} ET`;
}

/**
 * Returns the informational notice when live overnight US quotes are unavailable.
 */
export function getOvernightAvailabilityNotice(gap: CedearOvernightGap): string | null {
  if (gap.overnight_source_available) {
    return null;
  }
  if (gap.us_current_session === "OVERNIGHT" || gap.us_current_session === "MAINTENANCE") {
    return "Sin feed nocturno (20–04 ET)";
  }
  if (gap.us_current_session === "CLOSED") {
    return "EE.UU. cerrado";
  }
  return null;
}
