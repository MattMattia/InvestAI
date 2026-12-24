/**
 * Financial Formatting Utilities for InvestAI Enterprise Frontend.
 * Provides defensive decimal parsing, institutional bimonetary representations,
 * localized date-time rendering, and portfolio holding metrics calculation.
 */

import type { Holding, HoldingWithMetrics } from "@/types/api";

/**
 * Safely parses any numeric or decimal string representation into a finite JavaScript number.
 * Returns 0 if null, undefined, invalid string, or non-finite (NaN / Infinity).
 */
export function parseDecimalSafe(value: string | number | null | undefined): number {
  if (value === null || value === undefined) {
    return 0;
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : 0;
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return 0;
    // Replace any localized commas if formatted as "1.234,56" or clean standard strings
    const cleaned = trimmed.replace(/,/g, "");
    const parsed = Number(cleaned);
    return Number.isFinite(parsed) ? parsed : 0;
  }
  return 0;
}

/**
 * Formats a numeric or decimal string value as institutional currency (ARS or USD).
 * Uses institutional convention: "$ " for ARS and "US$ " for USD with standard thousand separators.
 * Example: 1250000.5 -> "US$ 1.250.000,50" or "$ 1.250.000,50"
 */
export function formatMoney(
  amount: string | number | null | undefined,
  currency: "ARS" | "USD" = "USD",
): string {
  const num = parseDecimalSafe(amount);
  const formatter = new Intl.NumberFormat("es-AR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });

  const prefix = currency === "ARS" ? "$ " : "US$ ";
  return `${prefix}${formatter.format(num)}`;
}

function roundHalfUp2(value: number): number {
  return Math.round(Number((value * 100).toPrecision(14))) / 100;
}

const USD_NATIVE_TICKERS = new Set(["AL30D", "GD30D", "AE38D", "AL35D", "GD35D"]);

/**
 * Resolves the native settlement currency ('ARS' or 'USD') of a BYMA instrument.
 * Prioritizes the authoritative currency reported by the server; falls back to
 * the ticker suffix/set only when the server currency is absent or unrecognized.
 */
export function inferAssetNativeCurrency(
  ticker: string | null | undefined,
  serverCurrency?: string | null,
): "ARS" | "USD" {
  const normalizedServer = serverCurrency?.trim().toUpperCase();
  if (normalizedServer === "ARS" || normalizedServer === "USD") {
    return normalizedServer;
  }
  if (!ticker) return "ARS";
  const clean = ticker.trim().toUpperCase();
  if (USD_NATIVE_TICKERS.has(clean)) {
    return "USD";
  }
  return "ARS";
}

/**
 * Formats a date string (ISO 8601) to standard Argentina locale (es-AR) in ART (UTC-3).
 * Appends 'Z' to naive UTC timestamps emitted by SQLite/FastAPI so they convert accurately to UTC-3.
 * Example: "2026-11-02T18:30:00" -> "02/11/2026 15:30"
 */
export function formatDate(isoString: string | null | undefined): string {
  if (!isoString) return "—";
  try {
    let normalized = isoString.trim();
    // If timestamp has time component but lacks 'Z' or explicit timezone offset (+HH:MM / -HH:MM), treat as UTC
    if (
      (normalized.includes("T") || /^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}/.test(normalized)) &&
      !normalized.endsWith("Z") &&
      !/[+-]\d{2}:?\d{2}$/.test(normalized)
    ) {
      normalized = normalized.replace(" ", "T") + "Z";
    }
    const date = new Date(normalized);
    if (isNaN(date.getTime())) return "—";
    return new Intl.DateTimeFormat("es-AR", {
      timeZone: "America/Argentina/Buenos_Aires",
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(date);
  } catch {
    return "—";
  }
}

/**
 * Formats a ratio as percentage with sign and 2 decimals.
 * Example: 0.125 -> "+12.50%", -0.04 -> "-4.00%"
 */
export function formatPercent(
  value: string | number | null | undefined,
  showSign: boolean = true,
): string {
  const num = parseDecimalSafe(value);
  const pct = num * 100;
  const sign = showSign && pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(2)}%`;
}

/**
 * Formats a ratio with semantic sign and metadata flags for financial chip styling.
 */
export function formatSignedPercent(value: string | number | null | undefined): {
  text: string;
  isPositive: boolean;
  isZero: boolean;
} {
  const num = parseDecimalSafe(value);
  const pct = num * 100;
  const isZero = Math.abs(pct) < 0.005;
  const isPositive = !isZero && pct > 0;
  const sign = isPositive ? "+" : "";

  return {
    text: `${sign}${pct.toFixed(2)}%`,
    isPositive,
    isZero,
  };
}

/**
 * Formats raw numeric values with thousand separators.
 */
export function formatNumber(
  value: string | number | null | undefined,
  decimals: number = 2,
): string {
  const num = parseDecimalSafe(value);
  return new Intl.NumberFormat("es-AR", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(num);
}

/**
 * Maps a holding DTO from the server into display metrics without recalculating
 * monetary amounts client-side.
 */
export function calculateHoldingMetrics(holding: Holding): HoldingWithMetrics {
  const qty = parseDecimalSafe(holding.quantity);
  const buyPrice = parseDecimalSafe(holding.average_buy_price);
  const curPrice = parseDecimalSafe(holding.current_price);
  const rawPriceUnit = holding.price_unit ?? holding.asset?.price_unit;
  const priceUnit: 1 | 100 = rawPriceUnit === 100 ? 100 : 1;

  const marketValue = parseDecimalSafe(holding.market_value_native ?? holding.market_value);
  const costBasis = parseDecimalSafe(holding.total_cost_native ?? holding.total_cost);
  const unrealizedPnl = parseDecimalSafe(holding.unrealized_pnl_native ?? holding.unrealized_pnl);
  // Backend reports unrealized_pnl_pct as a percentage (e.g. 5.46); formatSignedPercent expects a ratio.
  const unrealizedPnlPct = parseDecimalSafe(holding.unrealized_pnl_pct) / 100;
  const weightPct =
    holding.weight_pct === null || holding.weight_pct === undefined
      ? null
      : parseDecimalSafe(holding.weight_pct);

  const currency = inferAssetNativeCurrency(holding.asset_ticker, holding.asset?.currency);

  return {
    id: holding.id,
    portfolio_id: holding.portfolio_id,
    asset_ticker: holding.asset_ticker,
    quantity: qty,
    average_buy_price: buyPrice,
    current_price: curPrice,
    price_unit: priceUnit,
    price_freshness: holding.price_freshness,
    price_is_real: holding.price_is_real,
    scale_warning: holding.scale_warning ?? null,
    market_value: marketValue,
    cost_basis: costBasis,
    unrealized_pnl: unrealizedPnl,
    unrealized_pnl_pct: unrealizedPnlPct,
    weight_pct: weightPct,
    currency,
    asset: holding.asset,
  };
}

/**
 * Normalizes an audit report payload into a JavaScript object.
 * Safely parses JSON strings or returns native objects, with fallback to an empty object.
 */
export function normalizeSnapshotPayload(payload: unknown): Record<string, unknown> {
  if (!payload) return {};
  if (typeof payload === "object" && !Array.isArray(payload)) {
    return payload as Record<string, unknown>;
  }
  if (typeof payload === "string") {
    try {
      const parsed = JSON.parse(payload);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>;
      }
    } catch {
      return { raw: payload };
    }
  }
  return {};
}

/**
 * Computes institutional pre-trade cost breakdown for BYMA/CNV operations using
 * ROUND_HALF_UP-compatible rounding to match server Decimal settlement:
 * - Gross amount = round((quantity / priceUnit) * price, 2) (or grossAmountOverride)
 * - Broker fee = round(grossAmount * (brokerFeePct ?? 0.005), 2) (0.50% arancel estándar)
 * - Broker fee VAT = round(brokerFee * 0.21, 2) (21% IVA sobre arancel de intermediación)
 * - Market fee = round(grossAmount * (marketFeePct ?? 0.001), 2) (0.10% derechos de mercado BYMA / CNV)
 * - Total fees = round(brokerFee + brokerFeeVat + marketFee, 2)
 * - Net total = side === 'BUY' ? grossAmount + totalFees : grossAmount - totalFees
 */
export function calculateOrderCostBreakdown(params: {
  quantity: number;
  price: number;
  side: "BUY" | "SELL";
  priceUnit?: 1 | 100;
  grossAmountOverride?: number;
  brokerFeePct?: number;
  marketFeePct?: number;
}): {
  grossAmount: number;
  brokerFee: number;
  brokerFeeVat: number;
  marketFee: number;
  totalFees: number;
  netTotal: number;
} {
  const {
    quantity,
    price,
    side,
    priceUnit = 1,
    grossAmountOverride,
    brokerFeePct = 0.005,
    marketFeePct = 0.001,
  } = params;
  const q = Math.max(0, quantity);
  const p = Math.max(0, price);
  const unit = priceUnit === 100 ? 100 : 1;

  const grossAmount =
    grossAmountOverride !== undefined && Number.isFinite(grossAmountOverride)
      ? roundHalfUp2(Math.max(0, grossAmountOverride))
      : roundHalfUp2((q / unit) * p);
  const brokerFee = roundHalfUp2(grossAmount * brokerFeePct);
  const brokerFeeVat = roundHalfUp2(brokerFee * 0.21);
  const marketFee = roundHalfUp2(grossAmount * marketFeePct);
  const totalFees = roundHalfUp2(brokerFee + brokerFeeVat + marketFee);

  const netTotal =
    side === "BUY"
      ? roundHalfUp2(grossAmount + totalFees)
      : roundHalfUp2(Math.max(0, grossAmount - totalFees));

  return {
    grossAmount,
    brokerFee,
    brokerFeeVat,
    marketFee,
    totalFees,
    netTotal,
  };
}
