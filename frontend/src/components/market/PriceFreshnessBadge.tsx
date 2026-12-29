/**
 * Shared PriceFreshnessBadge component for InvestAI Enterprise.
 * Communicates whether a quote or holding valuation comes from a live,
 * delayed, stale-but-real, closed-session, or non-real (reference/missing) market price.
 * When optional market-session props are omitted (portfolio views), preserves
 * existing behavior unchanged.
 */

import { AlertTriangle, Clock } from "lucide-react";
import type React from "react";
import { deriveQuoteRowBadge } from "@/lib/marketStateLabel";
import type { DataFreshness, SessionState } from "@/types/api";

export interface PriceFreshnessBadgeProps {
  dataFreshness?: DataFreshness;
  priceIsReal?: boolean;
  lastRealUpdateAt?: string | null;
  /** Optional market-session props used by QuotesTable; omitted by portfolio views. */
  sessionState?: SessionState;
  dataSource?: string;
  isMarketClosed?: boolean;
}

export const PriceFreshnessBadge: React.FC<PriceFreshnessBadgeProps> = ({
  dataFreshness,
  priceIsReal,
  lastRealUpdateAt,
  sessionState,
  dataSource,
  isMarketClosed,
}) => {
  const hasMarketSessionContext =
    sessionState !== undefined || dataSource !== undefined || isMarketClosed !== undefined;

  if (hasMarketSessionContext) {
    const badgeKind = deriveQuoteRowBadge({
      sessionState,
      dataSource,
      dataFreshness,
      lastRealUpdateAt,
      priceIsReal,
      isMarketClosed,
    });

    if (badgeKind === "NO_REAL_PRICE") {
      return (
        <span
          role="img"
          aria-label="Sin cotización real vigente"
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-rose-950 text-rose-100 border border-rose-500/60 whitespace-nowrap"
        >
          <AlertTriangle className="h-3 w-3 text-rose-200 shrink-0" aria-hidden="true" />
          <span>Sin precio real</span>
        </span>
      );
    }

    if (badgeKind === "STALE") {
      return (
        <span
          role="img"
          aria-label="Cotización desactualizada"
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-rose-950 text-rose-100 border border-rose-500/60 whitespace-nowrap"
        >
          <AlertTriangle className="h-3 w-3 text-rose-200 shrink-0" aria-hidden="true" />
          <span>Desactualizado</span>
        </span>
      );
    }

    if (badgeKind === "CLOSED") {
      return (
        <span
          role="img"
          aria-label="Mercado cerrado"
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-slate-800 text-slate-200 border border-slate-600/70 whitespace-nowrap"
        >
          <Clock className="h-3 w-3 text-slate-300 shrink-0" aria-hidden="true" />
          <span>Cerrado</span>
        </span>
      );
    }

    if (badgeKind === "DELAYED") {
      return (
        <span
          role="img"
          aria-label="Cotización demorada"
          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-amber-950 text-amber-100 border border-amber-500/60 whitespace-nowrap"
        >
          <Clock className="h-3 w-3 text-amber-200 shrink-0" aria-hidden="true" />
          <span>Demorado</span>
        </span>
      );
    }

    return null;
  }

  const isNoRealPrice =
    priceIsReal === false ||
    (dataFreshness === "STALE" && priceIsReal !== true && !lastRealUpdateAt);

  if (isNoRealPrice) {
    return (
      <span
        role="img"
        aria-label="Sin cotización real vigente"
        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-rose-950 text-rose-100 border border-rose-500/60 whitespace-nowrap"
      >
        <AlertTriangle className="h-3 w-3 text-rose-200 shrink-0" aria-hidden="true" />
        <span>Sin precio real</span>
      </span>
    );
  }

  if (dataFreshness === "STALE" && (priceIsReal === true || Boolean(lastRealUpdateAt))) {
    return (
      <span
        role="img"
        aria-label="Cotización desactualizada"
        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-rose-950 text-rose-100 border border-rose-500/60 whitespace-nowrap"
      >
        <AlertTriangle className="h-3 w-3 text-rose-200 shrink-0" aria-hidden="true" />
        <span>Desactualizado</span>
      </span>
    );
  }

  if (dataFreshness === "DELAYED") {
    return (
      <span
        role="img"
        aria-label="Cotización demorada"
        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-amber-950 text-amber-100 border border-amber-500/60 whitespace-nowrap"
      >
        <Clock className="h-3 w-3 text-amber-200 shrink-0" aria-hidden="true" />
        <span>Demorado</span>
      </span>
    );
  }

  return null;
};
