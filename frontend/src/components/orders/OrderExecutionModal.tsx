/**
 * OrderExecutionModal Component for InvestAI Enterprise.
 * Uses authoritative server quotes and freshness telemetry from /market/live-quotes,
 * enforces c/100 VN pricing and market-session guards, computes ROUND_HALF_UP pre-trade
 * breakdowns, and never replays order creation if /execute fails after creation.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  Briefcase,
  CheckCircle2,
  Loader2,
  Lock,
  Receipt,
  ShieldAlert,
  TrendingUp,
  Wallet,
  X,
} from "lucide-react";
import type React from "react";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { PriceFreshnessBadge } from "@/components/market/PriceFreshnessBadge";
import { useAuth } from "@/hooks/useAuth";
import { usePortfolio, usePortfolios } from "@/hooks/usePortfolios";
import { extractErrorMessage } from "@/lib/apiClient";
import {
  calculateOrderCostBreakdown,
  formatMoney,
  inferAssetNativeCurrency,
  parseDecimalSafe,
} from "@/lib/formatters";
import { createIdempotencyKey } from "@/lib/idempotency";
import { fetchMarketFeed } from "@/lib/marketFeed";
import { marketKeys, orderKeys, portfolioKeys } from "@/lib/queryKeys";
import { orderService } from "@/services/orderService";
import type { CreateOrderPayload, MarketQuote, OrderRecord, Portfolio } from "@/types/api";

interface OrderExecutionModalProps {
  isOpen: boolean;
  onClose: () => void;
  initialTicker?: string;
  initialPrice?: number;
  initialCurrency?: "ARS" | "USD";
  initialPortfolioId?: string;
  onOrderCreated?: (order: OrderRecord) => void;
}

interface SpeciesOption {
  ticker: string;
  name: string;
  asset_type: "STOCK" | "CEDEAR" | "BOND" | "OTHER";
  currency: "ARS" | "USD";
  price_unit: 1 | 100;
  quote?: MarketQuote;
}

function normalizeSpeciesGroup(rawType: string | undefined): SpeciesOption["asset_type"] {
  const upper = (rawType || "").trim().toUpperCase();
  if (upper === "CEDEAR") return "CEDEAR";
  if (
    upper === "BOND" ||
    upper === "BOND_SOVEREIGN" ||
    upper === "BOND_CORPORATE" ||
    upper === "TREASURY_BILL"
  ) {
    return "BOND";
  }
  return "STOCK";
}

function formatServerPriceLabel(
  quote: MarketQuote | undefined,
  canDisplayServerPrice: boolean,
  currency: "ARS" | "USD",
  priceUnit: 1 | 100,
): string {
  if (!canDisplayServerPrice || !quote || quote.last_price <= 0) {
    return "Sin cotización real";
  }
  const suffix = priceUnit === 100 ? " (c/100 VN)" : "";
  return `${formatMoney(quote.last_price, currency)}${suffix}`;
}

export const OrderExecutionModal: React.FC<OrderExecutionModalProps> = ({
  isOpen,
  onClose,
  initialTicker = "GGAL",
  initialPrice,
  initialCurrency,
  initialPortfolioId,
  onOrderCreated,
}) => {
  const modalId = useId();
  const queryClient = useQueryClient();
  const { isAuthenticated, isTrader, isAdmin } = useAuth();
  const canTrade = isAuthenticated && (isTrader || isAdmin);

  const { data: portfolios = [] } = usePortfolios();
  const {
    data: liveFeed,
    isLoading: isLoadingFeed,
    isError: isFeedError,
  } = useQuery({
    queryKey: marketKeys.quotes("ALL"),
    queryFn: () => fetchMarketFeed(queryClient, false),
    enabled: isOpen,
    refetchOnMount: "always",
  });

  const isFeedFromBackend = Boolean(
    liveFeed && !isFeedError && liveFeed.data_source !== "CACHE_FALLBACK",
  );
  const feedQuotes = useMemo(() => (liveFeed?.quotes ? liveFeed.quotes : []), [liveFeed]);

  // Form State
  const [selectedPortfolioId, setSelectedPortfolioId] = useState<string>(initialPortfolioId || "");
  const [selectedTicker, setSelectedTicker] = useState<string>(
    (initialTicker || "GGAL").trim().toUpperCase(),
  );
  const [side, setSide] = useState<"BUY" | "SELL">("BUY");
  const [orderType, setOrderType] = useState<"MARKET" | "LIMIT">("MARKET");
  const [quantityInput, setQuantityInput] = useState<string>("10");
  const parsedQuantity = quantityInput.trim() === "" ? Number.NaN : Number(quantityInput);
  const isValidQuantity = Number.isInteger(parsedQuantity) && parsedQuantity >= 1;
  const quantity = isValidQuantity ? parsedQuantity : 0;
  // initialPrice is only allowed to pre-fill the editable LIMIT input, never MARKET.
  const [limitPriceInput, setLimitPriceInput] = useState<number | null>(
    initialPrice && initialPrice > 0 ? initialPrice : null,
  );
  const [justification, setJustification] = useState<string>("");
  const [autoExecuteOnSubmit, setAutoExecuteOnSubmit] = useState<boolean>(true);
  const [successOrder, setSuccessOrder] = useState<OrderRecord | null>(null);
  const [createdPendingOrder, setCreatedPendingOrder] = useState<OrderRecord | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const pendingOrder = useRef<{ signature: string; key: string } | null>(null);

  // Fetch full portfolio detail (including holdings array) for the selected portfolio
  const resolvedPortfolioId = selectedPortfolioId || initialPortfolioId || portfolios[0]?.id || "";
  const { data: detailedPortfolio } = usePortfolio(resolvedPortfolioId);

  const activePortfolio = useMemo<Portfolio | undefined>(() => {
    if (detailedPortfolio && detailedPortfolio.id === resolvedPortfolioId) {
      return detailedPortfolio;
    }
    return portfolios.find((p) => p.id === resolvedPortfolioId) || portfolios[0];
  }, [detailedPortfolio, portfolios, resolvedPortfolioId]);

  const holdingsByTicker = useMemo(() => {
    const map = new Map<string, NonNullable<Portfolio["holdings"]>[number]>();
    const list = detailedPortfolio?.holdings || activePortfolio?.holdings || [];
    for (const h of list) {
      const t = (h.asset_ticker || "").trim().toUpperCase();
      if (t) map.set(t, h);
    }
    return map;
  }, [detailedPortfolio, activePortfolio]);

  // Combined species catalog: server quotes + portfolio holdings metadata (never holding prices).
  const speciesOptions = useMemo<SpeciesOption[]>(() => {
    const map = new Map<string, SpeciesOption>();

    for (const q of feedQuotes) {
      const ticker = q.ticker.trim().toUpperCase();
      const unit: 1 | 100 = q.price_unit === 100 ? 100 : 1;
      map.set(ticker, {
        ticker,
        name: q.name,
        asset_type: normalizeSpeciesGroup(q.asset_type),
        currency: inferAssetNativeCurrency(ticker, q.currency),
        price_unit: unit,
        quote: q,
      });
    }

    for (const [ticker, h] of holdingsByTicker.entries()) {
      const existing = map.get(ticker);
      const holdingCurrency = inferAssetNativeCurrency(ticker, h.asset?.currency);
      const holdingUnit: 1 | 100 =
        h.price_unit === 100 || h.asset?.price_unit === 100 ? 100 : (existing?.price_unit ?? 1);
      if (existing) {
        map.set(ticker, {
          ...existing,
          currency: holdingCurrency,
          price_unit: holdingUnit,
          // Rule "Moneda distinta": a quote in another currency counts as missing
          quote: existing.currency === holdingCurrency ? existing.quote : undefined,
        });
      } else {
        map.set(ticker, {
          ticker,
          name: h.asset?.name || `${ticker} (Posición en Cartera)`,
          asset_type: normalizeSpeciesGroup(h.asset?.asset_type),
          currency: holdingCurrency,
          price_unit: holdingUnit,
        });
      }
    }

    return Array.from(map.values());
  }, [feedQuotes, holdingsByTicker]);

  const activeSpecies = useMemo<SpeciesOption>(() => {
    const clean = selectedTicker.trim().toUpperCase();
    return (
      speciesOptions.find((s) => s.ticker === clean) || {
        ticker: clean,
        name: clean,
        asset_type: "STOCK",
        currency: inferAssetNativeCurrency(clean, initialCurrency),
        price_unit: 1,
      }
    );
  }, [speciesOptions, selectedTicker, initialCurrency]);

  const activeHolding = holdingsByTicker.get(selectedTicker.trim().toUpperCase());
  const effectiveQuote = isFeedFromBackend ? activeSpecies.quote : undefined;

  const isMarketClosed = effectiveQuote?.market_open === false;
  const isPriceOutOfSession =
    effectiveQuote?.market_open !== false && effectiveQuote?.price_in_session === false;

  const hasExecutablePrice = Boolean(
    effectiveQuote &&
      effectiveQuote.last_price > 0 &&
      (effectiveQuote.data_freshness === "LIVE" || effectiveQuote.data_freshness === "DELAYED"),
  );
  const hasRealPriceWhenClosed = Boolean(
    effectiveQuote &&
      !liveFeed?.is_degraded &&
      effectiveQuote.last_price > 0 &&
      effectiveQuote.last_real_update_at !== null &&
      effectiveQuote.last_real_update_at !== undefined,
  );
  const canShowServerPrice = hasExecutablePrice || (isMarketClosed && hasRealPriceWhenClosed);
  const canCreateMarketOrder =
    !isLoadingFeed &&
    isFeedFromBackend &&
    (isMarketClosed ? hasRealPriceWhenClosed : hasExecutablePrice);

  const canAutoExecute = hasExecutablePrice && !isMarketClosed && !isPriceOutOfSession;
  const effectiveAutoExecute = canAutoExecute ? autoExecuteOnSubmit : false;

  const currency: "ARS" | "USD" = activeSpecies.currency;
  const priceUnit: 1 | 100 =
    effectiveQuote?.price_unit === 100 || activeSpecies.price_unit === 100 ? 100 : 1;

  // Sync initial props on open. Must not depend on query data: a background refetch would
  // wipe the form and the created-order guard, allowing the same order to be sent twice.
  useEffect(() => {
    if (isOpen) {
      setSelectedPortfolioId(initialPortfolioId || "");
      const cleanInitTicker = (initialTicker || "GGAL").trim().toUpperCase();
      setSelectedTicker(cleanInitTicker);
      setOrderType("MARKET");
      setLimitPriceInput(initialPrice && initialPrice > 0 ? initialPrice : null);
      setAutoExecuteOnSubmit(true);
      setSuccessOrder(null);
      setCreatedPendingOrder(null);
      setSubmitError(null);
    }
  }, [isOpen, initialPortfolioId, initialTicker, initialPrice]);

  // Pin the default portfolio so a reordered list cannot switch the destination mid-order
  const defaultPortfolioId = portfolios[0]?.id;
  useEffect(() => {
    if (isOpen && !selectedPortfolioId && defaultPortfolioId) {
      setSelectedPortfolioId(defaultPortfolioId);
    }
  }, [isOpen, selectedPortfolioId, defaultPortfolioId]);

  const handleSelectSpecies = (newTicker: string) => {
    const clean = newTicker.trim().toUpperCase();
    setSelectedTicker(clean);
    setLimitPriceInput(null);
    setCreatedPendingOrder(null);
    setSubmitError(null);
  };

  // Handle ESC key press
  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, onClose]);

  const serverPrice = canShowServerPrice && effectiveQuote ? effectiveQuote.last_price : null;
  const effectivePrice = orderType === "MARKET" ? serverPrice : limitPriceInput;
  const hasValidLimitPrice =
    limitPriceInput !== null && Number.isFinite(limitPriceInput) && limitPriceInput > 0;
  const hasValidPrice =
    orderType === "MARKET"
      ? canCreateMarketOrder && serverPrice !== null && serverPrice > 0
      : hasValidLimitPrice;

  // Pre-Trade Cost Breakdown
  const breakdown = useMemo(() => {
    return calculateOrderCostBreakdown({
      quantity,
      price: effectivePrice ?? 0,
      side,
      priceUnit,
    });
  }, [quantity, effectivePrice, side, priceUnit]);

  const currentHoldingShares = activeHolding
    ? Math.floor(parseDecimalSafe(activeHolding.quantity))
    : 0;

  const hasInsufficientHoldings =
    side === "SELL" && isValidQuantity && quantity > currentHoldingShares;

  const availableCash = useMemo(() => {
    if (!activePortfolio) return 0;
    return currency === "ARS"
      ? parseDecimalSafe(activePortfolio.cash_balance_ars)
      : parseDecimalSafe(activePortfolio.cash_balance_usd);
  }, [activePortfolio, currency]);

  const hasInsufficientCash =
    side === "BUY" && isValidQuantity && breakdown.netTotal > availableCash;

  const invalidateOrderQueries = (portfolioId: string) => {
    queryClient.invalidateQueries({ queryKey: portfolioKeys.lists() });
    queryClient.invalidateQueries({ queryKey: portfolioKeys.detail(portfolioId) });
    queryClient.invalidateQueries({ queryKey: orderKeys.all });
    queryClient.invalidateQueries({ queryKey: marketKeys.quotes("ALL") });
  };

  const orderMutation = useMutation({
    mutationFn: async ({
      payload,
      shouldExecute,
    }: {
      payload: CreateOrderPayload;
      shouldExecute: boolean;
    }): Promise<{ order: OrderRecord; executeError?: unknown; createdOnly?: boolean }> => {
      const created = await orderService.createOrder(payload);
      pendingOrder.current = null;
      if (!shouldExecute) {
        return { order: created };
      }
      try {
        const executed = await orderService.executeOrder(created.id);
        return { order: executed };
      } catch (executeError: unknown) {
        // Never retry createOrder when /execute fails: the order already exists on the server.
        return { order: created, executeError, createdOnly: true };
      }
    },
    onSuccess: ({ order, executeError, createdOnly }) => {
      invalidateOrderQueries(order.portfolio_id);
      if (createdOnly && executeError !== undefined) {
        setCreatedPendingOrder(order);
        setSubmitError(
          extractErrorMessage(
            executeError,
            "La orden fue creada como pendiente, pero falló la ejecución inmediata. Reintente desde la tabla de órdenes.",
          ),
        );
        return;
      }
      setSuccessOrder(order);
      setSubmitError(null);
      if (onOrderCreated) {
        onOrderCreated(order);
      }
    },
    onError: (err: unknown) => {
      void queryClient.invalidateQueries({ queryKey: orderKeys.all });
      setSubmitError(extractErrorMessage(err, "Error al despachar la orden a BYMA."));
    },
  });

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!canTrade || !activePortfolio || createdPendingOrder) return;
    if (!isValidQuantity) {
      setSubmitError("La cantidad debe ser un entero estrictamente positivo.");
      return;
    }
    if (!hasValidPrice) {
      setSubmitError(
        orderType === "MARKET"
          ? `Orden a mercado bloqueada: ${selectedTicker} no tiene cotización real vigente en el servidor.`
          : "Ingrese un precio límite mayor que cero.",
      );
      return;
    }
    if (hasInsufficientHoldings) {
      setSubmitError(
        `No dispone de tenencias suficientes para vender ${quantity} títulos de ${selectedTicker}.`,
      );
      return;
    }
    if (hasInsufficientCash) {
      setSubmitError(
        `Saldo de caja en ${currency} insuficiente para cubrir la compra con aranceles.`,
      );
      return;
    }

    const signature = [
      activePortfolio.id,
      selectedTicker,
      side,
      orderType,
      quantity,
      orderType === "LIMIT" ? limitPriceInput : "",
      justification.trim(),
    ].join("|");
    if (pendingOrder.current?.signature !== signature) {
      pendingOrder.current = { signature, key: createIdempotencyKey() };
    }

    setSubmitError(null);
    orderMutation.mutate({
      payload: {
        portfolio_id: activePortfolio.id,
        ticker: selectedTicker,
        side,
        order_type: orderType,
        quantity,
        price: orderType === "MARKET" ? null : limitPriceInput,
        currency,
        justification: justification.trim() || undefined,
        idempotency_key: pendingOrder.current.key,
      },
      shouldExecute: effectiveAutoExecute,
    });
  };

  if (!isOpen) return null;

  const isSubmitDisabled =
    !canTrade ||
    Boolean(createdPendingOrder) ||
    orderMutation.isPending ||
    isLoadingFeed ||
    !isValidQuantity ||
    !hasValidPrice ||
    hasInsufficientHoldings ||
    hasInsufficientCash;

  const isMarketBlockedNoRealPrice =
    !isLoadingFeed &&
    orderType === "MARKET" &&
    (!isFeedFromBackend || (isMarketClosed ? !hasRealPriceWhenClosed : !hasExecutablePrice));

  const showMarketClosedNotice = !isLoadingFeed && isMarketClosed && hasRealPriceWhenClosed;
  const showPriceOutOfSessionNotice =
    !isLoadingFeed &&
    !showMarketClosedNotice &&
    hasExecutablePrice &&
    !isMarketClosed &&
    isPriceOutOfSession;
  const showMarketDelayedNotice =
    !isLoadingFeed &&
    !showMarketClosedNotice &&
    !showPriceOutOfSessionNotice &&
    orderType === "MARKET" &&
    hasExecutablePrice &&
    effectiveQuote?.data_freshness === "DELAYED";
  const showLimitNoRealPriceNotice =
    !isLoadingFeed && !showMarketClosedNotice && orderType === "LIMIT" && !hasExecutablePrice;

  const isOrderSettled = successOrder?.status === "EXECUTED" || successOrder?.status === "FILLED";
  const pendingPriceLabel =
    successOrder?.order_type === "LIMIT" ? "Precio Límite:" : "Precio de Referencia:";

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={`${modalId}-title`}
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-950/80 backdrop-blur-sm animate-in fade-in duration-200"
    >
      <div className="relative w-full max-w-xl bg-slate-900 border border-slate-800 rounded-2xl shadow-2xl overflow-hidden flex flex-col max-h-[92vh]">
        {/* Modal Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-slate-800/80 bg-slate-950/40">
          <div className="flex items-center gap-2.5 min-w-0">
            <div
              className={`h-9 w-9 rounded-xl flex items-center justify-center font-bold text-xs shrink-0 ${
                side === "BUY"
                  ? "bg-emerald-500/20 text-emerald-400 border border-emerald-500/30"
                  : "bg-rose-500/20 text-rose-400 border border-rose-500/30"
              }`}
            >
              {side === "BUY" ? (
                <ArrowUpRight className="h-5 w-5" aria-hidden="true" />
              ) : (
                <ArrowDownRight className="h-5 w-5" aria-hidden="true" />
              )}
            </div>
            <div className="min-w-0">
              <h2
                id={`${modalId}-title`}
                className="text-base font-bold text-white tracking-tight flex items-center gap-2 flex-wrap"
              >
                <span>Operar Especie: {selectedTicker}</span>
                <span
                  className={`text-xs font-mono px-2 py-0.5 rounded border ${
                    currency === "USD"
                      ? "bg-amber-500/15 text-amber-300 border-amber-500/30"
                      : "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                  }`}
                >
                  {currency}
                </span>
              </h2>
              <div className="text-xs text-slate-300 font-mono flex flex-wrap items-center gap-2 mt-0.5">
                <span className="truncate max-w-[16rem] text-slate-400">{activeSpecies.name}</span>
                <span>•</span>
                <span>
                  Precio servidor:{" "}
                  {isLoadingFeed
                    ? "Cargando..."
                    : formatServerPriceLabel(
                        effectiveQuote,
                        canShowServerPrice,
                        currency,
                        priceUnit,
                      )}
                </span>
                {!isLoadingFeed && canShowServerPrice && effectiveQuote && (
                  <PriceFreshnessBadge
                    dataFreshness={effectiveQuote.data_freshness}
                    lastRealUpdateAt={effectiveQuote.last_real_update_at}
                  />
                )}
                {!isLoadingFeed && !canShowServerPrice && (
                  <PriceFreshnessBadge
                    dataFreshness="STALE"
                    lastRealUpdateAt={effectiveQuote?.last_real_update_at ?? null}
                  />
                )}
              </div>
            </div>
          </div>

          <button
            type="button"
            onClick={onClose}
            aria-label="Cerrar ventana"
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800 transition-colors"
            title="Cerrar ventana"
          >
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        </div>

        {/* Modal Body */}
        <div className="p-6 overflow-y-auto space-y-4">
          {/* RBAC Viewer Warning */}
          {!canTrade && (
            <div className="p-3.5 rounded-xl bg-amber-950 border border-amber-500/60 flex items-start gap-2.5 text-xs text-amber-100">
              <ShieldAlert className="h-4 w-4 text-amber-200 shrink-0 mt-0.5" aria-hidden="true" />
              <div>
                <span className="font-semibold block text-amber-50">
                  Cuenta en Modo Solo Lectura (VIEWER)
                </span>
                El despacho de órdenes al mercado exige privilegios de <strong>TRADER</strong> o{" "}
                <strong>ADMIN</strong>. Puede cambiar su rol en caliente haciendo clic sobre su
                usuario en el encabezado.
              </div>
            </div>
          )}

          {successOrder ? (
            <div className="p-6 rounded-2xl bg-emerald-950/30 border border-emerald-500/40 text-center space-y-4">
              <div className="h-12 w-12 rounded-full bg-emerald-500/20 border border-emerald-500/30 flex items-center justify-center text-emerald-400 mx-auto">
                <CheckCircle2 className="h-7 w-7" aria-hidden="true" />
              </div>
              <div>
                <h3 className="text-base font-bold text-white">
                  {isOrderSettled
                    ? "Orden Ejecutada y Liquidada en Cartera"
                    : "Orden Registrada en la FSM"}
                </h3>
                <p className="text-xs text-slate-300 font-mono mt-1">
                  ID: {successOrder.id.slice(0, 12)} • Estado FSM: {successOrder.status}
                </p>
              </div>

              <div className="p-4 rounded-xl bg-slate-950/60 border border-slate-800 text-left font-mono text-xs space-y-2">
                <div className="flex justify-between">
                  <span className="text-slate-400">Operación:</span>
                  <span
                    className={`font-bold ${
                      successOrder.side === "BUY" ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {successOrder.side === "BUY" ? "COMPRA" : "VENTA"} {successOrder.quantity}{" "}
                    {successOrder.ticker}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400">
                    {isOrderSettled ? "Precio Operado:" : pendingPriceLabel}
                  </span>
                  <span className="text-white">
                    {formatMoney(successOrder.price, successOrder.currency)}
                    {priceUnit === 100 ? " (c/100 VN)" : ""}
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-slate-400">Aranceles BYMA/CNV:</span>
                  <span className="text-amber-300">
                    {formatMoney(successOrder.total_fees, successOrder.currency)}
                  </span>
                </div>
                <div className="flex justify-between border-t border-slate-800 pt-1 font-bold">
                  <span className="text-slate-200">
                    {`${isOrderSettled ? "Total Liquidado" : "Total Estimado"} (${successOrder.currency}):`}
                  </span>
                  <span className="text-sky-400">
                    {formatMoney(successOrder.net_amount, successOrder.currency)}
                  </span>
                </div>
              </div>

              <button
                type="button"
                onClick={onClose}
                className="w-full py-2.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-white font-medium text-xs transition-colors"
              >
                Cerrar y Actualizar Cartera
              </button>
            </div>
          ) : (
            <form onSubmit={handleSubmit} className="space-y-4">
              {/* Destination Portfolio Selector & Species Selector */}
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <label
                    htmlFor={`${modalId}-portfolio`}
                    className="text-xs font-medium text-slate-300 flex items-center justify-between"
                  >
                    <span className="flex items-center gap-1.5">
                      <Briefcase className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                      Cartera Operativa:
                    </span>
                  </label>
                  <select
                    id={`${modalId}-portfolio`}
                    value={resolvedPortfolioId}
                    onChange={(e) => setSelectedPortfolioId(e.target.value)}
                    disabled={!canTrade || orderMutation.isPending}
                    className="w-full bg-slate-950 border border-slate-800 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 focus:outline-none focus:ring-1 focus:ring-sky-500"
                  >
                    {portfolios.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name} ({p.investor_profile})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5">
                  <label
                    htmlFor={`${modalId}-ticker`}
                    className="text-xs font-medium text-slate-300 flex items-center justify-between"
                  >
                    <span className="flex items-center gap-1.5">
                      <TrendingUp className="h-3.5 w-3.5 text-emerald-400" aria-hidden="true" />
                      Especie BYMA:
                    </span>
                    <span className="font-mono text-[10px] text-slate-400">
                      Tenencia: {currentHoldingShares} nominales
                    </span>
                  </label>
                  <select
                    id={`${modalId}-ticker`}
                    value={selectedTicker}
                    onChange={(e) => handleSelectSpecies(e.target.value)}
                    disabled={!canTrade || orderMutation.isPending}
                    aria-label="Seleccionar especie BYMA"
                    className="w-full bg-slate-950 border border-slate-800 rounded-xl px-3 py-2 text-xs font-mono text-white focus:outline-none focus:ring-1 focus:ring-sky-500"
                  >
                    <optgroup label="Acciones Líderes BYMA (ARS)">
                      {speciesOptions
                        .filter((s) => s.asset_type === "STOCK")
                        .map((s) => {
                          const hasQ = Boolean(
                            isFeedFromBackend &&
                              s.quote &&
                              s.quote.last_price > 0 &&
                              (s.quote.data_freshness === "LIVE" ||
                                s.quote.data_freshness === "DELAYED" ||
                                (s.quote.market_open === false && s.quote.last_real_update_at)),
                          );
                          return (
                            <option key={s.ticker} value={s.ticker}>
                              {s.ticker} —{" "}
                              {formatServerPriceLabel(s.quote, hasQ, s.currency, s.price_unit)} (
                              {s.name.slice(0, 22)})
                            </option>
                          );
                        })}
                    </optgroup>
                    <optgroup label="CEDEARs (ARS)">
                      {speciesOptions
                        .filter((s) => s.asset_type === "CEDEAR")
                        .map((s) => {
                          const hasQ = Boolean(
                            isFeedFromBackend &&
                              s.quote &&
                              s.quote.last_price > 0 &&
                              (s.quote.data_freshness === "LIVE" ||
                                s.quote.data_freshness === "DELAYED" ||
                                (s.quote.market_open === false && s.quote.last_real_update_at)),
                          );
                          return (
                            <option key={s.ticker} value={s.ticker}>
                              {s.ticker} —{" "}
                              {formatServerPriceLabel(s.quote, hasQ, s.currency, s.price_unit)} (
                              {s.name.slice(0, 22)})
                            </option>
                          );
                        })}
                    </optgroup>
                    <optgroup label="Bonos Soberanos (ARS / USD)">
                      {speciesOptions
                        .filter((s) => s.asset_type === "BOND")
                        .map((s) => {
                          const hasQ = Boolean(
                            isFeedFromBackend &&
                              s.quote &&
                              s.quote.last_price > 0 &&
                              (s.quote.data_freshness === "LIVE" ||
                                s.quote.data_freshness === "DELAYED" ||
                                (s.quote.market_open === false && s.quote.last_real_update_at)),
                          );
                          return (
                            <option key={s.ticker} value={s.ticker}>
                              {s.ticker} ({s.currency}) —{" "}
                              {formatServerPriceLabel(s.quote, hasQ, s.currency, s.price_unit)}
                            </option>
                          );
                        })}
                    </optgroup>
                  </select>
                </div>
              </div>

              {/* Liquidity & Inventory Status Bar */}
              {activePortfolio && (
                <div className="px-3.5 py-2 rounded-xl bg-slate-950/80 border border-slate-800/80 flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono">
                  <span className="text-slate-400 flex items-center gap-1.5">
                    <Wallet className="h-3.5 w-3.5 text-emerald-400" aria-hidden="true" />
                    Caja {currency} Disponible:{" "}
                    <strong className="text-slate-100">
                      {formatMoney(availableCash, currency)}
                    </strong>
                  </span>
                  <span className="text-slate-400">
                    Posición en {selectedTicker}:{" "}
                    <strong className="text-sky-400">
                      {currentHoldingShares.toLocaleString("es-AR")} títulos
                    </strong>
                  </span>
                </div>
              )}

              {/* Side Switcher (BUY vs SELL) */}
              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => setSide("BUY")}
                  disabled={!canTrade || orderMutation.isPending}
                  className={`py-2 px-3 rounded-xl text-xs font-mono font-bold flex items-center justify-center gap-1.5 transition-all ${
                    side === "BUY"
                      ? "bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 shadow-sm shadow-emerald-500/10"
                      : "bg-slate-950 text-slate-400 border border-slate-800 hover:text-slate-300"
                  }`}
                >
                  <ArrowUpRight className="h-4 w-4" aria-hidden="true" />
                  <span>COMPRA ({currency})</span>
                </button>

                <button
                  type="button"
                  onClick={() => setSide("SELL")}
                  disabled={!canTrade || orderMutation.isPending}
                  className={`py-2 px-3 rounded-xl text-xs font-mono font-bold flex items-center justify-center gap-1.5 transition-all ${
                    side === "SELL"
                      ? "bg-rose-500/20 text-rose-300 border border-rose-500/40 shadow-sm shadow-rose-500/10"
                      : "bg-slate-950 text-slate-400 border border-slate-800 hover:text-slate-300"
                  }`}
                >
                  <ArrowDownRight className="h-4 w-4" aria-hidden="true" />
                  <span>VENTA ({currency})</span>
                </button>
              </div>

              {/* Order Type & Quantity Inputs */}
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div className="space-y-1">
                  <span className="text-[11px] font-medium text-slate-400 font-mono">
                    Tipo de Orden:
                  </span>
                  <div className="grid grid-cols-2 gap-1.5">
                    <button
                      type="button"
                      onClick={() => {
                        setOrderType("MARKET");
                        setSubmitError(null);
                      }}
                      className={`py-1.5 text-xs font-mono rounded-lg transition-colors ${
                        orderType === "MARKET"
                          ? "bg-sky-500/20 text-sky-300 border border-sky-500/30"
                          : "bg-slate-950 text-slate-400 border border-slate-800"
                      }`}
                    >
                      MERCADO
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setOrderType("LIMIT");
                        setSubmitError(null);
                      }}
                      className={`py-1.5 text-xs font-mono rounded-lg transition-colors ${
                        orderType === "LIMIT"
                          ? "bg-sky-500/20 text-sky-300 border border-sky-500/30"
                          : "bg-slate-950 text-slate-400 border border-slate-800"
                      }`}
                    >
                      LÍMITE
                    </button>
                  </div>
                </div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <label
                      htmlFor={`${modalId}-quantity`}
                      className="text-[11px] font-medium text-slate-400 font-mono"
                    >
                      Cantidad (Nominal):
                    </label>
                    {side === "SELL" && currentHoldingShares > 0 && (
                      <div className="flex items-center gap-1">
                        {[
                          { label: "25%", pct: 0.25 },
                          { label: "50%", pct: 0.5 },
                          { label: "75%", pct: 0.75 },
                          { label: "100% (Máx)", pct: 1.0 },
                        ].map((btn) => (
                          <button
                            key={btn.label}
                            type="button"
                            onClick={() =>
                              setQuantityInput(
                                String(Math.max(1, Math.floor(currentHoldingShares * btn.pct))),
                              )
                            }
                            className="px-1.5 py-0.5 rounded bg-slate-800 hover:bg-sky-500/20 text-[9px] text-sky-300 border border-slate-700 transition-colors"
                          >
                            {btn.label}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                  <input
                    id={`${modalId}-quantity`}
                    type="number"
                    min="1"
                    step="1"
                    value={quantityInput}
                    onChange={(e) => setQuantityInput(e.target.value)}
                    disabled={!canTrade || orderMutation.isPending}
                    className="w-full bg-slate-950 border border-slate-800 rounded-xl px-3 py-1.5 text-xs font-mono text-white focus:outline-none focus:ring-1 focus:ring-sky-500"
                  />
                </div>
              </div>

              {/* Price Row (LIMIT only) */}
              {orderType === "LIMIT" && (
                <div className="space-y-1">
                  <label
                    htmlFor={`${modalId}-limit-price`}
                    className="text-[11px] font-medium text-slate-400 font-mono"
                  >
                    {priceUnit === 100
                      ? "Precio Límite (c/100 VN)"
                      : `Precio Límite (${currency}):`}
                  </label>
                  <input
                    id={`${modalId}-limit-price`}
                    type="number"
                    step="0.01"
                    min="0.01"
                    value={limitPriceInput ?? ""}
                    onChange={(e) => {
                      const parsed = Number.parseFloat(e.target.value);
                      setLimitPriceInput(Number.isFinite(parsed) ? parsed : null);
                    }}
                    disabled={!canTrade || orderMutation.isPending}
                    className="w-full bg-slate-950 border border-slate-800 rounded-xl px-3 py-1.5 text-xs font-mono text-white focus:outline-none focus:ring-1 focus:ring-sky-500"
                  />
                </div>
              )}

              {/* Justification & Immediate Execution Toggle */}
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 items-end">
                <div className="space-y-1">
                  <label
                    htmlFor={`${modalId}-justification`}
                    className="text-[11px] font-medium text-slate-400 font-mono"
                  >
                    Motivo / Justificación (Opcional):
                  </label>
                  <input
                    id={`${modalId}-justification`}
                    type="text"
                    placeholder="Ej: Rebalanceo táctico, toma de ganancias"
                    value={justification}
                    onChange={(e) => setJustification(e.target.value)}
                    disabled={!canTrade || orderMutation.isPending}
                    className="w-full bg-slate-950 border border-slate-800 rounded-xl px-3 py-1.5 text-xs text-slate-200 placeholder-slate-600 focus:outline-none focus:ring-1 focus:ring-sky-500 font-sans"
                  />
                </div>

                <label
                  htmlFor={`${modalId}-auto-exec`}
                  className={`flex items-center gap-2 px-3 py-1.5 rounded-xl bg-slate-950 border border-slate-800 text-xs select-none ${
                    canAutoExecute
                      ? "cursor-pointer text-slate-300"
                      : "cursor-not-allowed text-slate-500"
                  }`}
                >
                  <input
                    id={`${modalId}-auto-exec`}
                    type="checkbox"
                    checked={effectiveAutoExecute}
                    disabled={!canAutoExecute || orderMutation.isPending}
                    onChange={(e) => setAutoExecuteOnSubmit(e.target.checked)}
                    className="rounded accent-emerald-500 disabled:opacity-50"
                  />
                  <span className="font-mono text-[11px]">Ejecutar y liquidar de inmediato</span>
                </label>
              </div>

              {/* Pre-Trade Financial Cost Breakdown */}
              <div className="p-4 rounded-xl bg-slate-950 border border-slate-800/80 space-y-2">
                <div className="flex items-center justify-between text-xs font-mono text-slate-300 font-semibold pb-1.5 border-b border-slate-800/60">
                  <span className="flex items-center gap-1.5">
                    <Receipt className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                    Cómputo Pre-Trade de Comisiones ({currency})
                  </span>
                  <span className="text-[10px] text-slate-400 uppercase">Aranceles BYMA / CNV</span>
                </div>

                <div className="space-y-1 text-xs font-mono text-slate-400">
                  <div className="flex justify-between">
                    <span>
                      Subtotal Bruto ({priceUnit === 100 ? `${quantity} / 100` : quantity} x{" "}
                      {effectivePrice !== null
                        ? formatMoney(effectivePrice, currency)
                        : "sin precio"}
                      ):
                    </span>
                    <span className="text-slate-200 tabular-nums">
                      {formatMoney(breakdown.grossAmount, currency)}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span>Arancel Broker (0.50%):</span>
                    <span className="text-slate-300 tabular-nums">
                      {formatMoney(breakdown.brokerFee, currency)}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span>IVA Arancel (21%):</span>
                    <span className="text-slate-300 tabular-nums">
                      {formatMoney(breakdown.brokerFeeVat, currency)}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span>Derechos Mercado BYMA / CNV (0.10%):</span>
                    <span className="text-slate-300 tabular-nums">
                      {formatMoney(breakdown.marketFee, currency)}
                    </span>
                  </div>

                  <div className="flex justify-between pt-1 border-t border-slate-800/80 font-bold text-sm">
                    <span className="text-slate-200">
                      Total Neto a {side === "BUY" ? "Debitar" : "Acreditar"}:
                    </span>
                    <span
                      className={`tabular-nums ${
                        side === "BUY" ? "text-emerald-400" : "text-sky-400"
                      }`}
                    >
                      {formatMoney(breakdown.netTotal, currency)}
                    </span>
                  </div>
                </div>

                {orderType === "MARKET" && (
                  <p className="text-[11px] font-sans text-slate-400 pt-1 border-t border-slate-800/60">
                    Estimación pre-trade; el servidor liquida al último precio real vigente.
                  </p>
                )}
              </div>

              {/* Guard Notices (exact copy & ARIA roles from 03-frontend.md) */}
              {isMarketBlockedNoRealPrice && (
                <div
                  role="alert"
                  className="p-3 rounded-xl bg-rose-950 border border-rose-500/70 flex items-center gap-2 text-xs text-rose-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-rose-200" aria-hidden="true" />
                  <span>
                    Orden a mercado bloqueada: {selectedTicker} no tiene cotización real vigente en
                    el servidor.
                  </span>
                </div>
              )}

              {showMarketClosedNotice && (
                <div
                  role="status"
                  aria-live="polite"
                  className="p-3 rounded-xl bg-amber-950 border border-amber-500/70 flex items-center gap-2 text-xs text-amber-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-200" aria-hidden="true" />
                  <span>
                    Mercado cerrado: la orden queda pendiente y podrá ejecutarse cuando abra la
                    rueda.
                  </span>
                </div>
              )}

              {showPriceOutOfSessionNotice && (
                <div
                  role="status"
                  aria-live="polite"
                  className="p-3 rounded-xl bg-amber-950 border border-amber-500/70 flex items-center gap-2 text-xs text-amber-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-200" aria-hidden="true" />
                  <span>
                    Todavía no hay un precio de esta rueda para {selectedTicker}: la orden queda
                    pendiente.
                  </span>
                </div>
              )}

              {showMarketDelayedNotice && (
                <div
                  role="status"
                  aria-live="polite"
                  className="p-3 rounded-xl bg-amber-950 border border-amber-500/70 flex items-center gap-2 text-xs text-amber-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-200" aria-hidden="true" />
                  <span>
                    Cotización demorada: el servidor liquidará al último precio real vigente al
                    ejecutar.
                  </span>
                </div>
              )}

              {showLimitNoRealPriceNotice && (
                <div
                  role="status"
                  aria-live="polite"
                  className="p-3 rounded-xl bg-amber-950 border border-amber-500/70 flex items-center gap-2 text-xs text-amber-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-200" aria-hidden="true" />
                  <span>
                    Sin cotización real vigente para {selectedTicker}: la orden límite solo puede
                    guardarse como pendiente y no se ejecutará ahora.
                  </span>
                </div>
              )}

              {hasInsufficientHoldings && (
                <div
                  role="alert"
                  className="p-3 rounded-xl bg-rose-950 border border-rose-500/70 flex items-center gap-2 text-xs text-rose-50"
                >
                  <AlertCircle className="h-4 w-4 shrink-0 text-rose-200" aria-hidden="true" />
                  <span>
                    Tenencias insuficientes en cartera: posee {currentHoldingShares} títulos de{" "}
                    {selectedTicker}.
                  </span>
                </div>
              )}

              {hasInsufficientCash && (
                <div
                  role="alert"
                  className="p-3 rounded-xl bg-rose-950 border border-rose-500/70 flex items-center gap-2 text-xs text-rose-50"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0 text-rose-200" aria-hidden="true" />
                  <span>
                    Saldo de caja en {currency} insuficiente: dispone de{" "}
                    {formatMoney(availableCash, currency)} y la operación requiere{" "}
                    {formatMoney(breakdown.netTotal, currency)}.
                  </span>
                </div>
              )}

              {submitError && (
                <div
                  role="alert"
                  className="p-3 rounded-xl bg-rose-950 border border-rose-500/70 text-xs text-rose-50 flex items-center gap-2"
                >
                  <AlertCircle className="h-4 w-4 shrink-0 text-rose-200" aria-hidden="true" />
                  <span>{submitError}</span>
                </div>
              )}

              {/* Action Buttons */}
              <div className="flex items-center justify-end gap-3 pt-2">
                <button
                  type="button"
                  onClick={onClose}
                  disabled={orderMutation.isPending}
                  className="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-medium transition-colors"
                >
                  {createdPendingOrder ? "Cerrar" : "Cancelar"}
                </button>
                <button
                  type="submit"
                  disabled={isSubmitDisabled}
                  aria-disabled={isSubmitDisabled ? "true" : undefined}
                  className={`px-5 py-2.5 rounded-xl text-xs font-semibold shadow-lg transition-all flex items-center gap-2 ${
                    isSubmitDisabled
                      ? "bg-slate-800 text-slate-400 cursor-not-allowed border border-slate-700"
                      : side === "BUY"
                        ? "bg-emerald-700 hover:bg-emerald-800 text-white shadow-emerald-600/20"
                        : "bg-rose-600 hover:bg-rose-500 text-white shadow-rose-600/20"
                  }`}
                >
                  {orderMutation.isPending ? (
                    <>
                      <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                      <span>Enviando Orden a BYMA...</span>
                    </>
                  ) : isLoadingFeed ? (
                    <>
                      <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                      <span>Consultando precio del servidor...</span>
                    </>
                  ) : !canTrade ? (
                    <>
                      <Lock className="h-4 w-4" aria-hidden="true" />
                      <span>Acceso Restringido</span>
                    </>
                  ) : (
                    <span>
                      Confirmar {side === "BUY" ? "Compra" : "Venta"} (
                      {formatMoney(breakdown.netTotal, currency)})
                    </span>
                  )}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
};
