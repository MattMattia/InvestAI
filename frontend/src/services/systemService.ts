/**
 * System probes (/health, /metrics). Both live at the API origin root, outside /api/v1.
 */

import { apiClient } from "@/lib/apiClient";
import type { HealthResponse } from "@/types/api";

// Same origin as the API: relative in dev (Vite proxy), absolute if VITE_API_BASE_URL is.
function originRoot(): string {
  return new URL(apiClient.defaults.baseURL ?? "/", window.location.origin).origin;
}

export const systemService = {
  async getHealth(): Promise<HealthResponse> {
    const { data } = await apiClient.get<HealthResponse>("/health", { baseURL: originRoot() });
    // A misconfigured proxy answers 200 with the SPA HTML: that is not a healthy backend.
    if (typeof data?.status !== "string") {
      throw new Error("Unexpected /health payload");
    }
    return data;
  },

  async getMetrics(): Promise<string> {
    const { data } = await apiClient.get<string>("/metrics", {
      baseURL: originRoot(),
      responseType: "text",
      headers: { Accept: "text/plain" },
    });
    return data;
  },
};
