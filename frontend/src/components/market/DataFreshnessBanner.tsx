/**
 * Reusable DataFreshnessBanner Component for InvestAI Enterprise.
 * Surfaces STALE (`role="alert"`) and DELAYED (`role="status"`) market and FX
 * freshness telemetry with icon + text indicators and high WCAG AA contrast.
 * When optional market-session props are omitted (portfolio views), preserves
 * legacy MTM copy and semantics unchanged.
 */

import { AlertTriangle, Clock } from "lucide-react";
import type React from "react";
import { useEffect, useState } from "react";
import { deriveMarketVisualState } from "@/lib/marketStateLabel";
import type { DataFreshness } from "@/types/api";

export interface DataFreshnessBannerProps {
  dataFreshness?: DataFreshness;
  lastRealUpdateAt?: string | null;
  ageSeconds?: number | null;
  /** Client time (ms) when `ageSeconds` was measured, so the age keeps growing. */
  receivedAt?: number;
  fxDataFreshness?: DataFreshness;
  fxLastRealUpdateAt?: string | null;
  variant?: "banner" | "compact";
  contextLabel?: string;
  /** Optional market-session props used by MarketDataView; omitted by portfolio views. */
  isMarketOpen?: boolean;
  isDegraded?: boolean;
  isOffline?: boolean;
  hasRealQuotes?: boolean;
}

/**
 * Formats the elapsed time since `lastRealUpdateAt` in concise Spanish.
 * Returns `null` when `lastRealUpdateAt` is absent or invalid.
 */
export function formatFreshnessAge(
  lastRealUpdateAt: string | null | undefined,
  ageSeconds?: number | null,
): string | null {
  if (!lastRealUpdateAt || !lastRealUpdateAt.trim()) {
    return null;
  }

  let elapsedSeconds: number;
  if (typeof ageSeconds === "number" && Number.isFinite(ageSeconds) && ageSeconds >= 0) {
    elapsedSeconds = ageSeconds;
  } else {
    const parsedMs = Date.parse(lastRealUpdateAt);
    if (!Number.isFinite(parsedMs)) {
      return null;
    }
    elapsedSeconds = Math.max(0, Math.round((Date.now() - parsedMs) / 1000));
  }

  if (elapsedSeconds < 60) {
    return `hace ${Math.max(1, Math.round(elapsedSeconds))} s`;
  }
  if (elapsedSeconds < 3600) {
    return `hace ${Math.round(elapsedSeconds / 60)} min`;
  }
  if (elapsedSeconds < 86400) {
    const hours = Math.floor(elapsedSeconds / 3600);
    const minutes = Math.round((elapsedSeconds % 3600) / 60);
    if (minutes >= 60) {
      return `hace ${hours + 1} h`;
    }
    return minutes > 0 ? `hace ${hours} h ${minutes} min` : `hace ${hours} h`;
  }
  return `hace ${Math.floor(elapsedSeconds / 86400)} d`;
}

export const DataFreshnessBanner: React.FC<DataFreshnessBannerProps> = ({
  dataFreshness,
  lastRealUpdateAt,
  ageSeconds,
  receivedAt,
  fxDataFreshness,
  fxLastRealUpdateAt,
  variant = "banner",
  contextLabel,
  isMarketOpen,
  isDegraded,
  isOffline,
  hasRealQuotes,
}) => {
  const hasMarketSessionContext =
    isMarketOpen !== undefined ||
    isDegraded !== undefined ||
    isOffline !== undefined ||
    hasRealQuotes !== undefined;

  const isFxStale = fxDataFreshness === "STALE";

  const marketState = hasMarketSessionContext
    ? deriveMarketVisualState({
        isOpen: isMarketOpen ?? false,
        dataFreshness,
        isDegraded,
        isOffline,
        hasRealQuotes,
      })
    : null;

  const isStale = marketState
    ? marketState.bannerMode === "source_unavailable"
    : dataFreshness === "STALE";
  const isDelayed = marketState
    ? marketState.bannerMode === "delayed"
    : dataFreshness === "DELAYED";

  const isVisible = isStale || isDelayed || isFxStale;

  // A preserved payload does not change during an outage, so the banner re-renders itself.
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!isVisible) return;
    const timer = setInterval(() => setTick((tick) => tick + 1), 1000);
    return () => clearInterval(timer);
  }, [isVisible]);

  if (!isVisible) {
    return null;
  }

  const elapsedSinceReceipt = receivedAt ? Math.max(0, (Date.now() - receivedAt) / 1000) : 0;
  const currentAge = typeof ageSeconds === "number" ? ageSeconds + elapsedSinceReceipt : ageSeconds;
  const priceAge = formatFreshnessAge(lastRealUpdateAt, currentAge);
  const fxAge = formatFreshnessAge(fxLastRealUpdateAt);

  if (variant === "compact") {
    const isCompactAlert = isStale || isFxStale;
    const compactText = isStale
      ? priceAge
        ? `Precios MTM desactualizados (${priceAge})`
        : "Precios MTM desactualizados (sin cotizaciones reales)"
      : isFxStale
        ? "FX CCL/MEP desactualizado"
        : priceAge
          ? `Precios MTM demorados (${priceAge})`
          : "Precios MTM demorados";

    return (
      <div
        role="status"
        className={`inline-flex flex-wrap items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium leading-snug break-words ${
          isCompactAlert
            ? "bg-rose-950 border border-rose-500/70 text-rose-50"
            : "bg-amber-950 border border-amber-500/70 text-amber-50"
        }`}
      >
        {isCompactAlert ? (
          <AlertTriangle className="h-3.5 w-3.5 text-rose-200 shrink-0" aria-hidden="true" />
        ) : (
          <Clock className="h-3.5 w-3.5 text-amber-200 shrink-0" aria-hidden="true" />
        )}
        <span>{compactText}</span>
        {isStale && isFxStale && <span className="text-rose-100">· FX CCL/MEP desactualizado</span>}
      </div>
    );
  }

  if (isStale || isFxStale) {
    const prefix = contextLabel ? `${contextLabel}: ` : "";
    const staleHeadline = marketState
      ? "Fuente de cotizaciones caída o sin respuesta"
      : "Datos desactualizados";
    const primaryMessage = isStale
      ? priceAge
        ? `${prefix}${staleHeadline}: última cotización real ${priceAge}.`
        : `${prefix}${staleHeadline}: sin cotizaciones reales desde el inicio.`
      : priceAge
        ? `${prefix}Datos demorados: última cotización real ${priceAge}.`
        : `${prefix}Datos demorados: sin cotizaciones reales desde el inicio.`;

    const fxMessage = fxAge
      ? `Tipo de cambio CCL/MEP desactualizado: última cotización FX real ${fxAge}.`
      : "Tipo de cambio CCL/MEP desactualizado: sin cotizaciones FX reales desde el inicio.";

    return (
      <div
        role="alert"
        className="w-full rounded-xl bg-rose-950 border border-rose-500/70 px-4 py-3 text-rose-50 shadow-lg flex items-start gap-3"
      >
        <AlertTriangle className="h-5 w-5 text-rose-200 shrink-0 mt-0.5" aria-hidden="true" />
        <div className="min-w-0 flex-1 space-y-1 text-xs sm:text-sm leading-snug break-words">
          {(isStale || isDelayed) && <p className="font-semibold text-rose-50">{primaryMessage}</p>}
          {isFxStale && <p className="text-rose-100">{fxMessage}</p>}
        </div>
      </div>
    );
  }

  const delayedMessage = priceAge
    ? `Datos demorados: última cotización real ${priceAge}.`
    : "Datos demorados: sin cotizaciones reales desde el inicio.";

  return (
    <div
      role="status"
      className="w-full sm:w-fit rounded-xl bg-amber-950 border border-amber-500/70 px-3.5 py-2 text-amber-50 flex items-start sm:items-center gap-2 text-xs leading-snug break-words"
    >
      <Clock className="h-4 w-4 text-amber-200 shrink-0 mt-0.5 sm:mt-0" aria-hidden="true" />
      <span className="font-medium text-amber-50">{delayedMessage}</span>
    </div>
  );
};
