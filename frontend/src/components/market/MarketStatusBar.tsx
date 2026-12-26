/**
 * MarketStatusBar Component for InvestAI Enterprise.
 * Displays official BYMA market session status (open/closed semaphores), the active
 * official trading window, live Argentina Time (ART / UTC-3) and the manual quote
 * refresh trigger with auto-sync feedback.
 */

import { AlertTriangle, Clock, Radio, RefreshCw } from "lucide-react";
import type React from "react";
import { useEffect, useState } from "react";
import type { DataFreshness, MarketStatusInfo } from "@/types/api";

interface MarketStatusBarProps {
  status: MarketStatusInfo | null | undefined;
  onRefresh: () => void;
  isRefreshing?: boolean;
  dataFreshness?: DataFreshness;
  fxDataFreshness?: DataFreshness;
  cclRate?: number | null;
  mepRate?: number | null;
  marketOpenTime?: string;
  marketCloseTime?: string;
}

export const MarketStatusBar: React.FC<MarketStatusBarProps> = ({
  status,
  onRefresh,
  isRefreshing = false,
  dataFreshness,
  fxDataFreshness,
  cclRate,
  mepRate,
  marketOpenTime = "10:30",
  marketCloseTime = "18:00",
}) => {
  const [artTime, setArtTime] = useState<string>("");

  // Live seconds ticker in America/Argentina/Buenos_Aires (ART)
  useEffect(() => {
    const updateTime = () => {
      const formatter = new Intl.DateTimeFormat("es-AR", {
        timeZone: "America/Argentina/Buenos_Aires",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
      setArtTime(`${formatter.format(new Date())} ART`);
    };

    updateTime();
    const interval = setInterval(updateTime, 1000);
    return () => clearInterval(interval);
  }, []);

  const isOpen = status?.is_open ?? false;
  const isLive = dataFreshness === "LIVE";
  const isDelayed = dataFreshness === "DELAYED";
  const isStale = dataFreshness === "STALE";
  const isFxStale = fxDataFreshness === "STALE";
  const parsedCcl = cclRate !== null && cclRate !== undefined ? Number(cclRate) : Number.NaN;
  const parsedMep = mepRate !== null && mepRate !== undefined ? Number(mepRate) : Number.NaN;
  const safeCcl = Number.isFinite(parsedCcl) && parsedCcl > 0 ? parsedCcl : null;
  const safeMep = Number.isFinite(parsedMep) && parsedMep > 0 ? parsedMep : null;

  const feedBadgeStyle = isLive
    ? "bg-slate-950 border-emerald-500/40 text-emerald-300"
    : isDelayed
      ? "bg-amber-950 border-amber-500/70 text-amber-50"
      : isStale
        ? "bg-rose-950 border-rose-500/70 text-rose-50"
        : "bg-slate-950 border-slate-700 text-slate-200";

  const feedBadgeLabel = isLive
    ? "COTIZACIONES EN VIVO (AUTO-SYNC 5s)"
    : isDelayed
      ? "COTIZACIONES DEMORADAS (AUTO-SYNC 5s)"
      : isStale
        ? "COTIZACIONES DESACTUALIZADAS"
        : "SINCRONIZANDO COTIZACIONES...";

  return (
    <div className="w-full rounded-2xl bg-slate-900 border border-slate-800 p-4 shadow-xl flex flex-col lg:flex-row items-start lg:items-center justify-between gap-4">
      {/* Left: Semaphoric Status, BYMA info & Freshness Feed Badge */}
      <div className="flex items-center gap-3 flex-wrap min-w-0">
        <div
          className={`flex items-center gap-2 px-3 py-1.5 rounded-xl border text-xs font-mono font-bold uppercase tracking-wider shadow-sm transition-all max-w-full break-words ${
            isOpen
              ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30 shadow-emerald-500/10"
              : "bg-amber-950 text-amber-100 border-amber-500/40 shadow-amber-500/10"
          }`}
        >
          <span
            className={`h-2.5 w-2.5 shrink-0 rounded-full ${
              isOpen ? "bg-emerald-400 animate-pulse" : "bg-amber-400"
            }`}
            aria-hidden="true"
          />
          <span className="min-w-0 break-words">
            {isOpen ? "MERCADO ABIERTO" : "MERCADO CERRADO (MODO CONTINUO / AFTER-HOURS ACTIVO)"}
          </span>
        </div>

        {/* Official trading window currently in force */}
        <div className="flex items-center gap-2 px-3 py-1.5 rounded-xl bg-slate-950 border border-sky-500/30 font-mono text-xs text-sky-300 shadow-sm max-w-full break-words">
          <Clock className="h-3.5 w-3.5 shrink-0 text-sky-300" aria-hidden="true" />
          <span className="font-semibold tracking-wide tabular-nums">
            RUEDA BYMA: {marketOpenTime} – {marketCloseTime} ART
          </span>
        </div>

        {/* Freshness Feed Badge driven exclusively by data_freshness */}
        <div
          className={`flex items-center gap-2 px-3 py-1.5 rounded-xl border font-mono text-xs shadow-sm max-w-full break-words ${feedBadgeStyle}`}
        >
          {isLive ? (
            <Radio className="h-3.5 w-3.5 shrink-0 text-emerald-300" aria-hidden="true" />
          ) : isDelayed ? (
            <Clock className="h-3.5 w-3.5 shrink-0 text-amber-200" aria-hidden="true" />
          ) : isStale ? (
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-rose-200" aria-hidden="true" />
          ) : (
            <RefreshCw className="h-3.5 w-3.5 shrink-0 text-slate-300" aria-hidden="true" />
          )}
          <span className="font-semibold tracking-wide min-w-0 break-words">{feedBadgeLabel}</span>
        </div>

        {/* Real-time FX Rates (CCL & MEP) */}
        <div className="hidden sm:flex items-center gap-2 px-3 py-1.5 rounded-xl bg-slate-950 border border-slate-800 font-mono text-xs text-slate-300 flex-wrap">
          <span className="text-slate-400">CCL:</span>
          <span className="font-bold text-sky-300">
            {safeCcl !== null
              ? `$${safeCcl.toLocaleString("es-AR", {
                  minimumFractionDigits: 1,
                  maximumFractionDigits: 1,
                })}`
              : "—"}
          </span>
          <span className="text-slate-600" aria-hidden="true">
            |
          </span>
          <span className="text-slate-400">MEP:</span>
          <span className="font-bold text-emerald-300">
            {safeMep !== null
              ? `$${safeMep.toLocaleString("es-AR", {
                  minimumFractionDigits: 1,
                  maximumFractionDigits: 1,
                })}`
              : "—"}
          </span>
          {isFxStale && (
            <span className="inline-flex items-center gap-1 rounded bg-rose-950 border border-rose-500/60 px-1.5 py-0.5 text-[11px] font-semibold text-rose-100">
              <AlertTriangle className="h-3 w-3 shrink-0 text-rose-200" aria-hidden="true" />
              <span>FX desactualizado</span>
            </span>
          )}
        </div>
      </div>

      {/* Right: Live ART Clock & Refresh Button */}
      <div className="flex items-center gap-3 w-full lg:w-auto justify-between lg:justify-end">
        <div className="flex items-center gap-2 px-3 py-1.5 rounded-xl bg-slate-950 border border-slate-800/80 font-mono text-xs text-sky-300 tabular-nums">
          <Clock className="h-3.5 w-3.5 text-slate-400" aria-hidden="true" />
          <span>{artTime || "Cargando hora ART..."}</span>
        </div>

        <div className="flex flex-col items-end gap-1">
          <button
            type="button"
            onClick={onRefresh}
            disabled={isRefreshing}
            aria-busy={isRefreshing}
            className="min-w-[140px] sm:min-w-[176px] px-4 py-2 rounded-xl bg-gradient-to-r from-sky-700 to-indigo-600 hover:from-sky-800 hover:to-indigo-700 border border-sky-400/30 text-white font-semibold text-xs transition-all flex items-center justify-center gap-2 shadow-lg shadow-sky-600/25 active:scale-95 disabled:opacity-80 disabled:cursor-progress cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400 focus-visible:ring-offset-2 focus-visible:ring-offset-slate-900"
            title="Actualizar cotizaciones y sincronizar portafolios (MTM)"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 text-white ${isRefreshing ? "animate-spin" : ""}`}
              aria-hidden="true"
            />
            <span>{isRefreshing ? "Sincronizando MTM..." : "Actualizar"}</span>
          </button>
          <span className="flex items-center gap-1.5 text-[10px] font-mono text-slate-400">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
            <span>Auto-sync cada 5s</span>
          </span>
        </div>
      </div>
    </div>
  );
};
