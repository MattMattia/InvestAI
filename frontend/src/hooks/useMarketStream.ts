/**
 * Authenticated WebSocket stream hook for `/ws/market` with exponential backoff,
 * single-flight JWT renewal, 45s data watchdog, and automatic TanStack Query polling fallback
 * (L-07, T-1.2.12).
 */

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@/hooks/useAuth";
import { ApiError, refreshAccessToken } from "@/lib/apiClient";
import { authStorage } from "@/lib/authStorage";
import {
  buildMarketWsUrl,
  classifyCloseCode,
  computeBackoffMs,
  computeRateLimitRetryMs,
  decodeJwtExpMs,
  isNewerSnapshot,
  isRealFeedPayload,
  type MarketSnapshotFrameData,
  mergeMarketSnapshot,
  parseWsFrame,
  WS_MIN_RENEW_DELAY_MS,
  WS_RENEW_BEFORE_EXP_MS,
  WS_WATCHDOG_TIMEOUT_MS,
} from "@/lib/marketStream";
import { marketKeys } from "@/lib/queryKeys";
import type { LiveMarketFeedPayload } from "@/services/marketService";
import type { MarketDataFreshness } from "@/types/api";

export type MarketTransport = "ws" | "polling";

export interface UseMarketStreamResult {
  transport: MarketTransport;
  getLastSnapshot: () => MarketSnapshotFrameData | null;
  getTransport: () => MarketTransport;
}

function isAuthError(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 401 || err.status === 403);
}

export function useMarketStream(): UseMarketStreamResult {
  const queryClient = useQueryClient();
  const { isAuthenticated, user } = useAuth();
  const userId = user?.id ?? null;

  const [transport, setTransport] = useState<MarketTransport>("polling");
  const transportRef = useRef<MarketTransport>("polling");
  const lastSnapshotRef = useRef<MarketSnapshotFrameData | null>(null);

  const updateTransport = useCallback((next: MarketTransport) => {
    transportRef.current = next;
    setTransport(next);
  }, []);

  const getLastSnapshot = useCallback(() => lastSnapshotRef.current, []);
  const getTransport = useCallback(() => transportRef.current, []);

  useEffect(() => {
    if (!isAuthenticated || !userId || typeof WebSocket === "undefined") {
      updateTransport("polling");
      return;
    }

    let disposed = false;
    let socket: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let renewTimer: ReturnType<typeof setTimeout> | null = null;
    let watchdogTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;
    let authOkReceived = false;
    let authRetryAttempted = false;
    let lastGeneratedAt: string | null = lastSnapshotRef.current?.generated_at ?? null;
    let currentExpMs: number | null = null;

    const clearTimer = (timer: ReturnType<typeof setTimeout> | null) => {
      if (timer !== null) clearTimeout(timer);
    };

    const clearAllTimers = () => {
      clearTimer(reconnectTimer);
      clearTimer(renewTimer);
      clearTimer(watchdogTimer);
      reconnectTimer = null;
      renewTimer = null;
      watchdogTimer = null;
    };

    const detachAndClose = (ws: WebSocket | null) => {
      if (!ws) return;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onclose = null;
      ws.onerror = null;
      if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
        ws.close(1000, "client cleanup");
      }
    };

    const resetWatchdog = () => {
      clearTimer(watchdogTimer);
      watchdogTimer = setTimeout(() => {
        if (!disposed) {
          updateTransport("polling");
        }
      }, WS_WATCHDOG_TIMEOUT_MS);
    };

    const scheduleReconnect = (delayMs: number) => {
      if (disposed) return;
      clearTimer(reconnectTimer);
      reconnectTimer = setTimeout(() => {
        if (!disposed) connect();
      }, delayMs);
    };

    const scheduleRenewal = (expIso: string, ws: WebSocket) => {
      clearTimer(renewTimer);
      const expMs = Date.parse(expIso);
      if (Number.isNaN(expMs)) return;
      currentExpMs = expMs;
      const delayMs = Math.max(WS_MIN_RENEW_DELAY_MS, expMs - Date.now() - WS_RENEW_BEFORE_EXP_MS);

      renewTimer = setTimeout(async () => {
        if (disposed || socket !== ws || ws.readyState !== WebSocket.OPEN) return;
        const storedToken = authStorage.getAccessToken();
        const storedExpMs = decodeJwtExpMs(storedToken);
        if (
          storedToken &&
          storedExpMs !== null &&
          currentExpMs !== null &&
          storedExpMs > currentExpMs
        ) {
          ws.send(JSON.stringify({ type: "auth", token: storedToken }));
          return;
        }
        try {
          const freshToken = await refreshAccessToken();
          if (disposed || socket !== ws || ws.readyState !== WebSocket.OPEN) return;
          ws.send(JSON.stringify({ type: "auth", token: freshToken }));
        } catch (err) {
          if (disposed) return;
          if (isAuthError(err)) {
            clearAllTimers();
            updateTransport("polling");
            detachAndClose(ws);
            socket = null;
          }
        }
      }, delayMs);
    };

    const applySnapshot = async (snapshot: MarketSnapshotFrameData, ws: WebSocket) => {
      if (!isNewerSnapshot(snapshot.generated_at, lastGeneratedAt)) {
        return;
      }

      const cachedBefore = queryClient.getQueryData<LiveMarketFeedPayload>(
        marketKeys.quotes("ALL"),
      );
      if (!isRealFeedPayload(cachedBefore)) {
        void queryClient.invalidateQueries({
          queryKey: marketKeys.quotes("ALL"),
          exact: true,
        });
        return;
      }

      await queryClient.cancelQueries({
        queryKey: marketKeys.quotes("ALL"),
        exact: true,
      });
      // The socket may have closed while cancelling: a dead socket must not restore "ws".
      if (disposed || socket !== ws || !isNewerSnapshot(snapshot.generated_at, lastGeneratedAt)) {
        return;
      }

      const cached = queryClient.getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"));
      if (!isRealFeedPayload(cached)) {
        void queryClient.invalidateQueries({
          queryKey: marketKeys.quotes("ALL"),
          exact: true,
        });
        return;
      }

      lastGeneratedAt = snapshot.generated_at;
      lastSnapshotRef.current = snapshot;
      const merged = mergeMarketSnapshot(cached, snapshot);
      queryClient.setQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"), merged);
      queryClient.setQueryData<MarketDataFreshness>(marketKeys.freshness(), {
        data_freshness: merged.data_freshness ?? snapshot.freshness.data_freshness,
        last_real_update_at:
          merged.last_real_update_at !== undefined
            ? merged.last_real_update_at
            : snapshot.freshness.last_real_update_at,
        stale_after_seconds: merged.stale_after_seconds ?? snapshot.freshness.stale_after_seconds,
        delayed_after_seconds:
          merged.delayed_after_seconds ?? snapshot.freshness.delayed_after_seconds,
        age_seconds:
          merged.age_seconds !== undefined ? merged.age_seconds : snapshot.freshness.age_seconds,
        fx_data_freshness: merged.fx_data_freshness ?? snapshot.freshness.fx_data_freshness,
        fx_last_real_update_at:
          merged.fx_last_real_update_at !== undefined
            ? merged.fx_last_real_update_at
            : snapshot.freshness.fx_last_real_update_at,
      });
      if (authOkReceived) {
        updateTransport("ws");
      }
      resetWatchdog();
    };

    const handleClose = async (event: CloseEvent) => {
      clearTimer(renewTimer);
      clearTimer(watchdogTimer);
      renewTimer = null;
      watchdogTimer = null;
      socket = null;
      updateTransport("polling");

      if (disposed) return;

      const action = classifyCloseCode(event.code, event.reason);
      if (action === "stop") {
        return;
      }
      if (action === "rate_limit_retry") {
        scheduleReconnect(computeRateLimitRetryMs());
        return;
      }
      if (action === "refresh_and_retry") {
        if (authRetryAttempted) {
          return;
        }
        authRetryAttempted = true;
        try {
          await refreshAccessToken();
          if (disposed) return;
          scheduleReconnect(computeBackoffMs(attempt++));
        } catch (err) {
          if (disposed || isAuthError(err)) return;
          // The refresh never reached the server, so the single retry is still unused.
          authRetryAttempted = false;
          scheduleReconnect(computeBackoffMs(attempt++));
        }
        return;
      }

      scheduleReconnect(computeBackoffMs(attempt++));
    };

    const connect = () => {
      if (disposed) return;
      const token = authStorage.getAccessToken();
      if (!token) {
        updateTransport("polling");
        return;
      }

      authOkReceived = false;
      const ws = new WebSocket(buildMarketWsUrl());
      socket = ws;

      ws.onopen = () => {
        if (disposed || socket !== ws) return;
        const currentToken = authStorage.getAccessToken();
        if (!currentToken) {
          detachAndClose(ws);
          socket = null;
          return;
        }
        ws.send(JSON.stringify({ type: "auth", token: currentToken }));
      };

      ws.onmessage = (event: MessageEvent) => {
        if (disposed || socket !== ws) return;
        const frame = parseWsFrame(event.data);
        if (!frame) return;

        if (frame.type === "auth.ok") {
          authOkReceived = true;
          authRetryAttempted = false;
          attempt = 0;
          scheduleRenewal(frame.exp, ws);
          if (
            lastGeneratedAt &&
            Date.now() - Date.parse(lastGeneratedAt) < WS_WATCHDOG_TIMEOUT_MS
          ) {
            updateTransport("ws");
            resetWatchdog();
          }
          return;
        }
        if (frame.type === "ping") {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "pong" }));
          }
          return;
        }
        if (frame.type === "market.snapshot") {
          void applySnapshot(frame.data, ws);
        }
      };

      ws.onclose = (event: CloseEvent) => {
        if (disposed || socket !== ws) return;
        void handleClose(event);
      };

      ws.onerror = () => {
        // Close event drives reconnect and transport transition.
      };
    };

    connect();

    return () => {
      disposed = true;
      clearAllTimers();
      detachAndClose(socket);
      socket = null;
      updateTransport("polling");
    };
  }, [isAuthenticated, userId, queryClient, updateTransport]);

  return { transport, getLastSnapshot, getTransport };
}
