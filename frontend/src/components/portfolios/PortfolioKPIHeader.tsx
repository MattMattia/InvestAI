/**
 * Analytical KPI Header for Portfolio Detail View in InvestAI Enterprise.
 * Displays navigation back-button, risk profile badge, bimonetary valuations,
 * aggregated unrealized P&L telemetry, and quick actions for Treasury (Cash),
 * Portfolio Settings/Delete, and Assisted Order Execution.
 */

import {
  AlertTriangle,
  ArrowDownRight,
  ArrowLeft,
  ArrowUpRight,
  Briefcase,
  Coins,
  DollarSign,
  Minus,
  Plus,
  Settings,
  TrendingUp,
  Wallet,
} from "lucide-react";
import type React from "react";
import { DataFreshnessBanner } from "@/components/market/DataFreshnessBanner";
import { useMarketFreshness } from "@/hooks/useMarketFreshness";
import { formatMoney, formatSignedPercent } from "@/lib/formatters";
import { navigateToPortfoliosList } from "@/lib/navigation";
import type { InvestorProfile, Portfolio } from "@/types/api";

interface PortfolioKPIHeaderProps {
  portfolio: Portfolio;
  onNewOrder?: () => void;
  onManageCash?: () => void;
  onEditPortfolio?: () => void;
}

export const PortfolioKPIHeader: React.FC<PortfolioKPIHeaderProps> = ({
  portfolio,
  onNewOrder,
  onManageCash,
  onEditPortfolio,
}) => {
  const profile = (portfolio.investor_profile || "MODERATE")
    .toString()
    .toUpperCase() as InvestorProfile;
  const { data: freshness, dataUpdatedAt, isError: isFreshnessError } = useMarketFreshness();

  const profileBadgeStyle =
    {
      CONSERVATIVE: "bg-sky-500/10 text-sky-400 border-sky-500/30",
      MODERATE: "bg-emerald-500/10 text-emerald-400 border-emerald-500/30",
      AGGRESSIVE: "bg-purple-500/10 text-purple-400 border-purple-500/30",
    }[profile] || "bg-slate-800 text-slate-300 border-slate-700";

  const holdingsCount =
    typeof portfolio.holdings_count === "number"
      ? portfolio.holdings_count
      : (portfolio.holdings?.length ?? 0);
  const isFxUnavailable = portfolio.valuation_status === "FX_UNAVAILABLE";
  const staleTickers = portfolio.stale_tickers ?? [];

  const totalArs = portfolio.total_market_value_ars;
  const totalUsd = portfolio.total_market_value_usd;
  const totalCostArs = portfolio.total_cost_ars;
  const unrealizedPnlArs = portfolio.unrealized_pnl_ars;
  // Server sends unrealized_pnl_pct as a percentage (e.g. "5.46"); formatSignedPercent expects a ratio.
  const hasPnlPct =
    portfolio.unrealized_pnl_pct !== null && portfolio.unrealized_pnl_pct !== undefined;
  const pnlMetrics = hasPnlPct
    ? formatSignedPercent(Number(portfolio.unrealized_pnl_pct) / 100)
    : null;
  const isProfit = Boolean(pnlMetrics?.isPositive);
  const isLoss = Boolean(pnlMetrics && !pnlMetrics.isPositive && !pnlMetrics.isZero);

  return (
    <div className="space-y-5">
      {/* Top Bar: Back Button, Title, ID, Risk Badge, Action Buttons */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => navigateToPortfoliosList()}
            className="p-2 rounded-lg bg-slate-900 border border-slate-800 text-slate-400 hover:text-white hover:bg-slate-800 transition-colors shadow-sm flex items-center gap-1.5 text-xs"
            title="Volver al catálogo de portafolios"
          >
            <ArrowLeft className="h-4 w-4" />
            <span className="hidden sm:inline font-medium">Portafolios</span>
          </button>

          <div className="h-6 w-px bg-slate-800 hidden sm:block" />

          <div>
            <div className="flex items-center gap-2.5 flex-wrap">
              <h1 className="text-xl font-bold tracking-tight text-white">{portfolio.name}</h1>
              <span
                className={`text-[10px] font-mono uppercase px-2 py-0.5 rounded border font-semibold tracking-wider ${profileBadgeStyle}`}
              >
                {profile}
              </span>
            </div>
            <div className="flex items-center gap-2 text-[11px] text-slate-400 font-mono mt-0.5">
              <span>ID: {portfolio.id.slice(0, 12)}</span>
              <span>•</span>
              <span>{holdingsCount} activos en cartera</span>
            </div>
          </div>
        </div>

        {/* Institutional Action Buttons */}
        <div className="flex flex-wrap items-center gap-2 self-start sm:self-auto">
          {onManageCash && (
            <button
              type="button"
              onClick={onManageCash}
              className="px-3 py-2 rounded-xl bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-300 border border-emerald-500/30 font-medium text-xs transition-all flex items-center gap-1.5 active:scale-95"
              title="Depositar o retirar liquidez en ARS y USD"
            >
              <Wallet className="h-3.5 w-3.5" />
              <span>Depositar / Caja</span>
            </button>
          )}

          {onEditPortfolio && (
            <button
              type="button"
              onClick={onEditPortfolio}
              className="px-3 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 text-slate-300 border border-slate-700 font-medium text-xs transition-all flex items-center gap-1.5 active:scale-95"
              title="Editar nombre, perfil de riesgo o eliminar cartera"
            >
              <Settings className="h-3.5 w-3.5 text-slate-400" />
              <span>Ajustes</span>
            </button>
          )}

          {onNewOrder && (
            <button
              type="button"
              onClick={onNewOrder}
              className="px-3.5 py-2 rounded-xl bg-sky-700 hover:bg-sky-800 text-white font-medium text-xs shadow-lg shadow-sky-600/20 transition-all flex items-center gap-1.5 active:scale-95"
            >
              <Plus className="h-4 w-4" />
              <span>Nueva Orden</span>
            </button>
          )}
        </div>
      </div>

      {/* Market & FX Freshness Warning for MTM Valuation */}
      <DataFreshnessBanner
        dataFreshness={freshness?.data_freshness}
        lastRealUpdateAt={freshness?.last_real_update_at}
        ageSeconds={freshness?.age_seconds}
        receivedAt={dataUpdatedAt}
        fxDataFreshness={freshness?.fx_data_freshness}
        fxLastRealUpdateAt={freshness?.fx_last_real_update_at}
        variant="banner"
      />

      {isFreshnessError && (
        <div
          role="alert"
          className="w-full rounded-xl bg-rose-950 border border-rose-500/70 px-4 py-3 text-rose-50 shadow-lg flex items-start gap-3 text-xs sm:text-sm"
        >
          <AlertTriangle className="h-5 w-5 text-rose-200 shrink-0 mt-0.5" aria-hidden="true" />
          <span>
            No se pudo verificar la frescura de precios con el servidor. Las valuaciones pueden
            estar desactualizadas.
          </span>
        </div>
      )}

      {isFxUnavailable && (
        <div
          role="alert"
          className="w-full rounded-xl bg-rose-950 border border-rose-500/70 px-4 py-3 text-rose-50 shadow-lg flex items-start gap-3 text-xs sm:text-sm"
        >
          <AlertTriangle className="h-5 w-5 text-rose-200 shrink-0 mt-0.5" aria-hidden="true" />
          <span>
            Sin tipo de cambio CCL real disponible: los saldos en ARS y USD se informan por
            separado.
          </span>
        </div>
      )}

      {staleTickers.length > 0 && (
        <div
          role="status"
          aria-live="polite"
          className="w-full rounded-xl bg-amber-950 border border-amber-500/70 px-4 py-3 text-amber-50 flex items-start gap-3 text-xs sm:text-sm"
        >
          <AlertTriangle className="h-5 w-5 text-amber-200 shrink-0 mt-0.5" aria-hidden="true" />
          <span>
            Valuación parcial con precios de referencia (sin cotización real vigente:{" "}
            {staleTickers.join(", ")}).
          </span>
        </div>
      )}

      {/* KPI Cards Grid */}
      <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
        {/* Valuación ARS */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <Coins className="h-3 w-3 text-emerald-400" aria-hidden="true" />
            Valuación ARS
          </span>
          <div className="text-base font-bold font-mono text-emerald-400 mt-1 tabular-nums">
            {totalArs !== null && totalArs !== undefined ? formatMoney(totalArs, "ARS") : "—"}
          </div>
          <span className="text-[9px] text-slate-400 font-mono mt-0.5">
            {isFxUnavailable && portfolio.subtotal_ars !== undefined
              ? `Subtotal ARS: ${formatMoney(portfolio.subtotal_ars, "ARS")}`
              : "Total MTM Implícito"}
          </span>
        </div>

        {/* Valuación USD */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <DollarSign className="h-3 w-3 text-sky-400" aria-hidden="true" />
            Valuación USD
          </span>
          <div className="text-base font-bold font-mono text-sky-400 mt-1 tabular-nums">
            {totalUsd !== null && totalUsd !== undefined ? formatMoney(totalUsd, "USD") : "—"}
          </div>
          <span className="text-[9px] text-slate-400 font-mono mt-0.5">
            {isFxUnavailable && portfolio.subtotal_usd !== undefined
              ? `Subtotal USD: ${formatMoney(portfolio.subtotal_usd, "USD")}`
              : "Divisa Dura Cable"}
          </span>
        </div>

        {/* Caja ARS */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <Wallet className="h-3 w-3 text-emerald-400" aria-hidden="true" />
            Caja ARS
          </span>
          <div className="text-base font-bold font-mono text-slate-200 mt-1 tabular-nums">
            {formatMoney(portfolio.cash_balance_ars, "ARS")}
          </div>
          <span className="text-[9px] text-slate-400 font-mono mt-0.5">Liquidación T+1/T+2</span>
        </div>

        {/* Caja USD */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <Wallet className="h-3 w-3 text-sky-400" aria-hidden="true" />
            Caja USD
          </span>
          <div className="text-base font-bold font-mono text-slate-200 mt-1 tabular-nums">
            {formatMoney(portfolio.cash_balance_usd, "USD")}
          </div>
          <span className="text-[9px] text-slate-400 font-mono mt-0.5">Saldo Disponible</span>
        </div>

        {/* Total Invertido */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <Briefcase className="h-3 w-3 text-slate-400" aria-hidden="true" />
            Total Invertido
          </span>
          <div className="text-base font-bold font-mono text-slate-200 mt-1 tabular-nums">
            {totalCostArs !== null && totalCostArs !== undefined
              ? formatMoney(totalCostArs, "ARS")
              : "—"}
          </div>
          <span className="text-[9px] text-slate-400 font-mono mt-0.5">Costo Base Contable</span>
        </div>

        {/* P&L no Realizado */}
        <div className="p-3.5 rounded-xl bg-slate-900 border border-slate-800 shadow-sm flex flex-col justify-between">
          <span className="text-[10px] font-mono uppercase text-slate-400 flex items-center gap-1">
            <TrendingUp className="h-3 w-3 text-slate-400" aria-hidden="true" />
            P&L no Realizado
          </span>
          <div
            className={`text-base font-bold font-mono mt-1 tabular-nums ${
              isProfit ? "text-emerald-400" : isLoss ? "text-rose-400" : "text-slate-200"
            }`}
          >
            {unrealizedPnlArs !== null && unrealizedPnlArs !== undefined
              ? formatMoney(unrealizedPnlArs, "ARS")
              : "—"}
          </div>
          <div className="flex items-center gap-1 mt-0.5">
            {pnlMetrics ? (
              <span
                className={`text-[10px] font-mono font-semibold flex items-center ${
                  isProfit ? "text-emerald-400" : isLoss ? "text-rose-400" : "text-slate-400"
                }`}
              >
                {isProfit && <ArrowUpRight className="h-3 w-3 inline" aria-hidden="true" />}
                {isLoss && <ArrowDownRight className="h-3 w-3 inline" aria-hidden="true" />}
                {pnlMetrics.isZero && <Minus className="h-3 w-3 inline" aria-hidden="true" />}
                {pnlMetrics.text}
              </span>
            ) : (
              <span className="text-[10px] font-mono text-slate-400">—</span>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
