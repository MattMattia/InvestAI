import type { QueryClient } from "@tanstack/react-query";
import { isRealFeedPayload } from "@/lib/marketStream";
import { marketKeys } from "@/lib/queryKeys";
import { type LiveMarketFeedPayload, marketService } from "@/services/marketService";

function buildOfflineFeed(): LiveMarketFeedPayload {
  return {
    quotes: [],
    ccl_rate: null,
    mep_rate: null,
    data_source: "CACHE_FALLBACK",
    updated_at: new Date().toISOString(),
    data_freshness: "STALE",
    last_real_update_at: null,
    age_seconds: null,
    fx_data_freshness: "STALE",
    fx_last_real_update_at: null,
  };
}

/**
 * Shared queryFn for `marketKeys.quotes("ALL")`.
 * Preserves the last real feed marked STALE (including every quote) when the server
 * fails or falls back to CACHE_FALLBACK.
 */
export async function fetchMarketFeed(
  queryClient: QueryClient,
  forceRefresh = false,
): Promise<LiveMarketFeedPayload> {
  let next: LiveMarketFeedPayload;
  try {
    next = await marketService.getLiveMarketFeed("ALL", forceRefresh);
  } catch {
    next = buildOfflineFeed();
  }

  // Read after the request: a WS snapshot may have updated the cache while it was in flight.
  const prev = queryClient.getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"));
  if (next.data_source === "CACHE_FALLBACK" && isRealFeedPayload(prev)) {
    return {
      ...prev,
      is_degraded: true,
      data_freshness: "STALE",
      fx_data_freshness: "STALE",
      quotes: prev.quotes.map((quote) => ({
        ...quote,
        data_freshness: "STALE",
      })),
    };
  }

  return next;
}
