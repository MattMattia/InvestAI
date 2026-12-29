/**
 * QuotesTable Component for InvestAI Enterprise.
 * High-density institutional dark table for real-time BYMA market data.
 * Displays tickers, asset classifications, tabular pricing, informational CEDEAR
 * overnight gap projections, semaphoric daily changes, intradiary highs/lows,
 * and volume with interactive row selection.
 * The ticker button is the keyboard and screen reader path; the row click is a mouse shortcut.
 */

import { AlertTriangle, ArrowDownRight, ArrowUpRight, Minus } from "lucide-react";
import type React from "react";
import { formatMoney } from "@/lib/formatters";
import {
  deriveMarketVisualState,
  formatBymaCloseDateIfNotToday,
  formatUsSessionTime,
  getCedearGapReasonLabel,
  getOvernightAvailabilityNotice,
} from "@/lib/marketStateLabel";
import type { DataFreshness, MarketQuote } from "@/types/api";
import { PriceFreshnessBadge } from "./PriceFreshnessBadge";

interface QuotesTableProps {
  quotes: MarketQuote[];
  selectedTicker: string;
  onSelectTicker: (ticker: string) => void;
  onTradeTicker?: (quote: MarketQuote) => void;
  isLoading?: boolean;
  isOffline?: boolean;
  isDegraded?: boolean;
  isMarketOpen?: boolean;
  dataFreshness?: DataFreshness;
}

function renderCedearGapCell(
  quote: MarketQuote,
  isFeedUnreliable: boolean,
  now: Date,
): React.ReactNode {
  if (quote.asset_type !== "CEDEAR") {
    return (
      <span className="text-slate-400">
        <span aria-hidden="true">—</span>
        <span className="sr-only">No aplica</span>
      </span>
    );
  }

  const isRowUnreliable =
    isFeedUnreliable || quote.data_freshness === "STALE" || quote.data_source === "CACHE_FALLBACK";

  if (isRowUnreliable) {
    return (
      <div className="flex flex-col items-end gap-0.5">
        <span className="text-slate-400" aria-hidden="true">
          —
        </span>
        <span className="font-sans text-[10px] text-slate-300 whitespace-nowrap">
          Sin datos vigentes
        </span>
      </div>
    );
  }

  const gap = quote.overnight_gap;
  if (
    gap &&
    gap.gap_pct !== null &&
    gap.theoretical_price_ars !== null &&
    Number.isFinite(gap.gap_pct) &&
    Number.isFinite(gap.theoretical_price_ars)
  ) {
    const isZero = Math.abs(gap.gap_pct) < 0.005;
    const isPositive = !isZero && gap.gap_pct > 0;
    const pctText = isZero ? "0.00%" : `${isPositive ? "+" : ""}${gap.gap_pct.toFixed(2)}%`;
    const srDirection = isZero
      ? "Brecha neutra"
      : isPositive
        ? "Brecha positiva"
        : "Brecha negativa";

    const closeDateSuffix = formatBymaCloseDateIfNotToday(gap.byma_close_at, now);
    const bymaCloseLabel =
      gap.byma_close_ars !== null && Number.isFinite(gap.byma_close_ars)
        ? `Cierre ${formatMoney(gap.byma_close_ars, "ARS")}${
            closeDateSuffix ? ` (${closeDateSuffix})` : ""
          }`
        : null;
    const usTimeLabel = formatUsSessionTime(gap.us_price_session, gap.us_price_at);
    const secondaryParts = [bymaCloseLabel, usTimeLabel].filter(Boolean);
    const availabilityNotice = getOvernightAvailabilityNotice(gap);

    return (
      <div className="flex flex-col items-end gap-0.5">
        <div className="inline-flex items-center justify-end gap-1.5 whitespace-nowrap">
          <span
            className={`inline-flex items-center gap-0.5 font-semibold ${
              isZero ? "text-slate-300" : isPositive ? "text-emerald-400" : "text-rose-400"
            }`}
          >
            {isZero ? (
              <Minus className="h-3 w-3 shrink-0" aria-hidden="true" />
            ) : isPositive ? (
              <ArrowUpRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            ) : (
              <ArrowDownRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            )}
            <span className="sr-only">{srDirection}</span>
            <span>{pctText}</span>
          </span>
          <span className="text-slate-200 font-medium">
            Teór. {formatMoney(gap.theoretical_price_ars, "ARS")}
          </span>
        </div>
        {secondaryParts.length > 0 && (
          <div className="text-[10px] font-sans text-slate-300 whitespace-nowrap">
            {secondaryParts.join(" · ")}
          </div>
        )}
        {availabilityNotice && (
          <div
            className={`text-[10px] font-sans whitespace-nowrap ${
              gap.us_current_session === "CLOSED" ? "text-slate-300" : "text-amber-200"
            }`}
          >
            {availabilityNotice}
          </div>
        )}
      </div>
    );
  }

  if (gap?.gap_reason === "BYMA_MARKET_OPEN") {
    return <span className="font-sans text-xs text-slate-300 whitespace-nowrap">En rueda</span>;
  }

  return (
    <div className="flex flex-col items-end gap-0.5">
      <span className="text-slate-400" aria-hidden="true">
        —
      </span>
      <span className="font-sans text-[10px] text-slate-300 whitespace-nowrap">
        {getCedearGapReasonLabel(gap?.gap_reason)}
      </span>
    </div>
  );
}

export const QuotesTable: React.FC<QuotesTableProps> = ({
  quotes,
  selectedTicker,
  onSelectTicker,
  onTradeTicker,
  isLoading = false,
  isOffline = false,
  isDegraded = false,
  isMarketOpen,
  dataFreshness,
}) => {
  const now = new Date();
  const isFeedUnreliable = isOffline || isDegraded || dataFreshness === "STALE";
  const visualState = deriveMarketVisualState({
    isOpen: isMarketOpen ?? true,
    dataFreshness,
    isDegraded,
    isOffline,
  });

  return (
    <div className="relative w-full rounded-2xl bg-slate-900 border border-slate-800 shadow-xl overflow-hidden flex flex-col">
      {/* Table Container with Horizontal Scroll */}
      <div className="relative overflow-x-auto">
        <table className="w-full text-left text-xs border-collapse">
          <thead>
            <tr className="border-b border-slate-800/80 bg-slate-950/60 font-mono uppercase text-[11px] text-slate-300 tracking-wider">
              <th className="py-3 px-3">Especie</th>
              <th className="py-3 px-3">Denominación</th>
              <th className="py-3 px-2.5">Tipo</th>
              <th className="py-3 px-3 text-right">Último Precio</th>
              <th className="py-3 px-3 text-right min-w-[175px]">
                <span>Brecha Proy.</span>
                <span className="block normal-case font-sans text-[10px] font-normal tracking-normal text-slate-300 mt-0.5">
                  Informativa · fuera de rueda BYMA
                </span>
              </th>
              <th className="py-3 px-3 text-right">Var. Diaria</th>
              <th className="py-3 px-3 text-right">Máx / Mín Día</th>
              <th className="py-3 px-3 text-right">Volumen</th>
              <th className="py-3 px-3 text-center">Acción</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/60 font-mono">
            {isLoading && quotes.length === 0 ? (
              <tr>
                <td colSpan={9} className="py-12 text-center text-slate-400 font-sans">
                  <div className="flex items-center justify-center gap-2">
                    <span className="h-4 w-4 rounded-full border-2 border-sky-400 border-t-transparent animate-spin" />
                    <span>Cargando cotizaciones de mercado en tiempo real...</span>
                  </div>
                </td>
              </tr>
            ) : isOffline ? null : quotes.length === 0 ? (
              <tr>
                <td colSpan={9} className="py-12 text-center text-slate-400 font-sans">
                  No se encontraron especies coincidentes con el criterio de búsqueda.
                </td>
              </tr>
            ) : (
              quotes.map((q) => {
                const isSelected = q.ticker === selectedTicker;
                const isPositive = q.change_pct > 0;
                const isZero = Math.abs(q.change_pct) < 0.001;
                const sign = isPositive ? "+" : "";
                const quoteHasRealPrice =
                  q.data_source !== "CACHE_FALLBACK" && q.last_real_update_at !== null;

                return (
                  <tr
                    key={q.ticker}
                    onClick={() => onSelectTicker(q.ticker)}
                    className={`cursor-pointer transition-all select-none ${
                      isSelected
                        ? "bg-sky-500/15 border-l-4 border-l-sky-500 text-slate-100"
                        : "hover:bg-slate-800/50 text-slate-300 border-l-4 border-l-transparent"
                    }`}
                  >
                    {/* Ticker */}
                    <td className="py-3 px-3 font-bold text-white text-xs tracking-tight">
                      <div className="flex flex-col items-start gap-1">
                        <button
                          type="button"
                          aria-current={isSelected ? "true" : undefined}
                          onClick={(e) => {
                            e.stopPropagation();
                            onSelectTicker(q.ticker);
                          }}
                          className="rounded font-bold cursor-pointer focus-visible:outline focus-visible:outline-2 focus-visible:outline-sky-400"
                        >
                          {q.ticker}
                        </button>
                        <PriceFreshnessBadge
                          dataFreshness={q.data_freshness}
                          priceIsReal={quoteHasRealPrice}
                          lastRealUpdateAt={q.last_real_update_at}
                          sessionState={q.session_state}
                          dataSource={q.data_source}
                          isMarketClosed={isMarketOpen === false}
                        />
                      </div>
                    </td>

                    {/* Company / Instrument Name */}
                    <td
                      title={q.name}
                      className="py-3 px-3 font-sans text-slate-300 text-xs truncate max-w-[180px]"
                    >
                      {q.name}
                    </td>

                    {/* Asset Type Chip */}
                    <td className="py-3 px-2.5">
                      <span
                        className={`text-[10px] font-semibold px-2 py-0.5 rounded border tracking-wider ${
                          q.asset_type === "STOCK"
                            ? "bg-sky-500/15 text-sky-300 border-sky-500/30"
                            : q.asset_type === "CEDEAR"
                              ? "bg-indigo-500/15 text-indigo-300 border-indigo-500/30"
                              : "bg-amber-500/15 text-amber-300 border-amber-500/30"
                        }`}
                      >
                        {q.asset_type}
                      </span>
                    </td>

                    {/* Last Price */}
                    <td className="py-3 px-3 text-right font-bold text-slate-100 tabular-nums whitespace-nowrap">
                      {formatMoney(q.last_price, q.currency)}
                    </td>

                    {/* Informational CEDEAR Overnight Gap */}
                    <td className="py-3 px-3 text-right tabular-nums">
                      {renderCedearGapCell(q, isFeedUnreliable, now)}
                    </td>

                    {/* Daily Variation (% and Nominal) */}
                    <td className="py-3 px-3 text-right tabular-nums whitespace-nowrap">
                      <div
                        className={`inline-flex items-center gap-1 font-semibold ${
                          isZero
                            ? "text-slate-400"
                            : isPositive
                              ? "text-emerald-400"
                              : "text-rose-400"
                        }`}
                      >
                        {isZero ? (
                          <Minus className="h-3 w-3" aria-hidden="true" />
                        ) : isPositive ? (
                          <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                        ) : (
                          <ArrowDownRight className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>
                          {sign}
                          {q.change_pct.toFixed(2)}%
                        </span>
                      </div>
                      <div className="text-[10px] text-slate-400">
                        {sign}
                        {formatMoney(q.change_nominal, q.currency)}
                      </div>
                    </td>

                    {/* Intradiary Range (High / Low) */}
                    <td className="py-3 px-3 text-right tabular-nums text-slate-400 whitespace-nowrap">
                      <div>{q.high_price ? q.high_price.toFixed(2) : "—"}</div>
                      <div className="text-[10px] text-slate-400">
                        {q.low_price ? q.low_price.toFixed(2) : "—"}
                      </div>
                    </td>

                    {/* Volume (Shares & Millions ARS/USD) */}
                    <td className="py-3 px-3 text-right tabular-nums text-slate-300 whitespace-nowrap">
                      <div>
                        {q.volume_shares !== undefined && Number.isFinite(q.volume_shares)
                          ? q.volume_shares.toLocaleString("es-AR")
                          : "—"}
                      </div>
                      {q.volume_amount !== undefined && q.volume_amount > 0 && (
                        <div className="text-[10px] text-slate-400">
                          {q.volume_amount >= 1_000_000
                            ? `$ ${(q.volume_amount / 1_000_000).toFixed(1)}M`
                            : `$ ${q.volume_amount.toLocaleString("es-AR")}`}
                        </div>
                      )}
                    </td>

                    {/* Action: Operar */}
                    <td className="py-3 px-3 text-center">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          if (onTradeTicker) onTradeTicker(q);
                        }}
                        className="px-2.5 py-1 rounded-lg bg-sky-600/20 hover:bg-sky-800 text-sky-300 hover:text-white border border-sky-500/30 text-[11px] font-medium transition-all shadow-sm active:scale-95 focus-visible:outline focus-visible:outline-2 focus-visible:outline-sky-400"
                      >
                        Operar
                      </button>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {!isLoading && isOffline && (
        <div className="py-10 px-4 text-center">
          <div
            role="alert"
            className="inline-flex items-center gap-2 rounded-xl bg-rose-950 border border-rose-500/70 px-4 py-3 text-xs text-rose-50"
          >
            <AlertTriangle className="h-4 w-4 shrink-0 text-rose-200" aria-hidden="true" />
            <span>
              No se pudo conectar con el servidor de cotizaciones. Sin precios disponibles.
            </span>
          </div>
        </div>
      )}

      {/* Table Footer info */}
      <div className="px-4 py-3 border-t border-slate-800 bg-slate-950/40 flex flex-wrap items-center justify-between gap-2 text-xs text-slate-400 font-mono">
        <span>Mostrando {quotes.length} especies de BYMA</span>
        <span>{visualState.footerFreshnessLabel}</span>
      </div>
    </div>
  );
};
