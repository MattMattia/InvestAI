/**
 * React Query Hook for Market Data & FX Freshness telemetry.
 * Consumes GET /api/v1/market/freshness for views that do not poll /live-quotes.
 */

import { type UseQueryResult, useQuery } from "@tanstack/react-query";
import { marketKeys } from "@/lib/queryKeys";
import { marketService } from "@/services/marketService";
import type { MarketDataFreshness } from "@/types/api";

export function useMarketFreshness(): UseQueryResult<MarketDataFreshness, Error> {
  return useQuery({
    queryKey: marketKeys.freshness(),
    queryFn: () => marketService.getMarketFreshness(),
    refetchInterval: 30_000,
    staleTime: 10_000,
    retry: 1,
  });
}
