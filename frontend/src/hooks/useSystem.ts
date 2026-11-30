/**
 * Shared server-state hooks for the system probes: one queryFn per systemKeys key.
 */

import { useQuery } from "@tanstack/react-query";
import { systemKeys } from "@/lib/queryKeys";
import { systemService } from "@/services/systemService";

const HEALTH_REFETCH_MS = 10_000;
const METRICS_REFETCH_MS = 15_000;

export function useSystemHealth() {
  return useQuery({
    queryKey: systemKeys.health(),
    queryFn: systemService.getHealth,
    refetchInterval: HEALTH_REFETCH_MS,
  });
}

export function useSystemMetrics(enabled: boolean) {
  return useQuery({
    queryKey: systemKeys.metrics(),
    queryFn: systemService.getMetrics,
    enabled,
    refetchInterval: METRICS_REFETCH_MS,
  });
}
