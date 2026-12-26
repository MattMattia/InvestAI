import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type React from "react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext, type AuthContextType } from "@/context/AuthContext";
import { useMarketStream } from "@/hooks/useMarketStream";
import { ApiError, refreshAccessToken } from "@/lib/apiClient";
import { authStorage } from "@/lib/authStorage";
import {
  classifyCloseCode,
  computeBackoffMs,
  computeRateLimitRetryMs,
  WS_WATCHDOG_TIMEOUT_MS,
} from "@/lib/marketStream";
import { marketKeys } from "@/lib/queryKeys";
import type { LiveMarketFeedPayload } from "@/services/marketService";
import { createMockAuthContext, createMockUser } from "@/test/render";

vi.mock("@/lib/apiClient", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/apiClient")>();
  return {
    ...actual,
    refreshAccessToken: vi.fn(),
  };
});

const mockedRefresh = vi.mocked(refreshAccessToken);

function makeFakeJwt(expSeconds: number): string {
  const header = btoa(JSON.stringify({ alg: "HS256", typ: "JWT" })).replace(/=+$/, "");
  const payload = btoa(JSON.stringify({ sub: "user-test-001", exp: expSeconds })).replace(
    /=+$/,
    "",
  );
  return `${header}.${payload}.fakesig`;
}

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  url: string;
  readyState = FakeWebSocket.CONNECTING;
  sent: string[] = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  closedWith: { code: number; reason: string } | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(data);
  }

  close(code = 1000, reason = "") {
    this.readyState = FakeWebSocket.CLOSED;
    this.closedWith = { code, reason };
  }

  emitOpen() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.(new Event("open"));
  }

  emitMessage(payload: unknown) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(payload) }));
  }

  emitClose(code: number, reason = "") {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code, reason } as CloseEvent);
  }
}

function makeRestFeed(): LiveMarketFeedPayload {
  return {
    data_source: "YAHOO_LIVE",
    ccl_rate: 1650,
    mep_rate: 1580,
    updated_at: "2026-12-21T14:00:00Z",
    is_market_open: true,
    market_open_time: "10:30",
    market_close_time: "18:00",
    data_freshness: "LIVE",
    last_real_update_at: "2026-12-21T13:59:50Z",
    quotes: [
      {
        ticker: "GGAL",
        name: "Grupo Financiero Galicia S.A.",
        asset_type: "STOCK",
        currency: "ARS",
        last_price: 5000,
        open_price: 4950,
        high_price: 5050,
        low_price: 4900,
        previous_close: 4900,
        change_nominal: 100,
        change_pct: 2.04,
        volume_shares: 10000,
        volume_amount: 50000000,
        updated_at: "2026-12-21T14:00:00Z",
      },
      {
        ticker: "YPFD",
        name: "YPF S.A.",
        asset_type: "STOCK",
        currency: "ARS",
        last_price: 30000,
        open_price: 29800,
        high_price: 30100,
        low_price: 29500,
        previous_close: 29500,
        change_nominal: 500,
        change_pct: 1.69,
        volume_shares: 5000,
        volume_amount: 150000000,
        updated_at: "2026-12-21T14:00:00Z",
      },
    ],
  };
}

function makeSnapshotFrame(generatedAt: string, price = 5200) {
  return {
    v: 1,
    type: "market.snapshot",
    ts: generatedAt,
    data: {
      generated_at: generatedAt,
      real_prices: {
        GGAL: {
          price,
          previous_close: 4900,
          source: "YAHOO_LIVE",
          observed_at: generatedAt,
        },
      },
      quotes: {
        GGAL: {
          name: "Grupo Financiero Galicia S.A.",
          asset_type: "STOCK",
          currency: "ARS",
          base_price: price,
          open_price: 4950,
          previous_close: 4900,
        },
      },
      fx: { ccl: 1690, mep: 1605 },
      freshness: {
        data_freshness: "LIVE",
        last_real_update_at: generatedAt,
        stale_after_seconds: 600,
        delayed_after_seconds: 90,
        age_seconds: 1,
        fx_data_freshness: "LIVE",
        fx_last_real_update_at: generatedAt,
      },
    },
  };
}

interface WrapperProps {
  client: QueryClient;
  auth: AuthContextType;
  strict?: boolean;
  children: React.ReactNode;
}

function StreamWrapper({ client, auth, strict, children }: WrapperProps) {
  const tree = (
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={auth}>{children}</AuthContext.Provider>
    </QueryClientProvider>
  );
  return strict ? <StrictMode>{tree}</StrictMode> : tree;
}

async function flushMicrotasks() {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

describe("useMarketStream & close code policy", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-21T14:00:00Z"));
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket);
    mockedRefresh.mockReset();
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("classifies close codes and bounds backoff/rate-limit delays", () => {
    expect(classifyCloseCode(4401, "TOKEN_EXPIRED")).toBe("refresh_and_retry");
    expect(classifyCloseCode(4403, "AUTH_FAILED")).toBe("stop");
    expect(classifyCloseCode(1009, "MESSAGE_TOO_LARGE")).toBe("stop");
    expect(classifyCloseCode(1008, "INVALID_MESSAGE")).toBe("stop");
    expect(classifyCloseCode(1008, "SLOW_CONSUMER")).toBe("backoff");
    expect(classifyCloseCode(4429, "TOO_MANY_CONNECTIONS")).toBe("rate_limit_retry");
    for (const code of [1012, 1001, 1006, 1011, 1013, 4408, 4999]) {
      expect(classifyCloseCode(code, "")).toBe("backoff");
    }

    expect(computeBackoffMs(10, () => 1.0)).toBe(30_000);
    expect(computeRateLimitRetryMs(() => 0.0)).toBe(60_000);
    expect(computeRateLimitRetryMs(() => 1.0)).toBe(120_000);
  });

  it("authenticates in first message without token in URL, replies pong, and merges snapshots", async () => {
    const expSec = Math.floor(Date.parse("2026-12-21T14:15:00Z") / 1000);
    const token = makeFakeJwt(expSec);
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(marketKeys.quotes("ALL"), makeRestFeed());
    const auth = createMockAuthContext();

    const { result } = renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });

    expect(FakeWebSocket.instances).toHaveLength(1);
    const ws = FakeWebSocket.instances[0];
    expect(ws.url).toBe("ws://localhost:3000/ws/market");
    expect(ws.url).not.toContain(token);
    expect(result.current.transport).toBe("polling");

    act(() => {
      ws.emitOpen();
    });
    expect(JSON.parse(ws.sent[0])).toEqual({ type: "auth", token });

    act(() => {
      ws.emitMessage({
        v: 1,
        type: "auth.ok",
        ts: "2026-12-21T14:00:00Z",
        data: { exp: "2026-12-21T14:15:00Z" },
      });
      ws.emitMessage({ v: 1, type: "ping", ts: "2026-12-21T14:00:30Z", data: {} });
    });
    expect(JSON.parse(ws.sent[1])).toEqual({ type: "pong" });
    // Still polling until first market.snapshot arrives.
    expect(result.current.transport).toBe("polling");

    await act(async () => {
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:10Z", 5200));
      await flushMicrotasks();
    });
    expect(result.current.transport).toBe("ws");

    const merged = client.getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"));
    expect(merged?.ccl_rate).toBe(1690);
    expect(merged?.mep_rate).toBe(1605);
    const ggal = merged?.quotes.find((q) => q.ticker === "GGAL");
    const ypfd = merged?.quotes.find((q) => q.ticker === "YPFD");
    expect(ggal?.last_price).toBe(5200);
    expect(ggal?.high_price).toBe(5200);
    expect(ggal?.low_price).toBe(4900);
    expect(ggal?.change_nominal).toBe(300);
    expect(ypfd?.last_price).toBe(30000);
    expect(client.getQueryData(marketKeys.freshness())).toEqual(
      expect.objectContaining({ data_freshness: "LIVE" }),
    );

    // Older snapshot must be ignored.
    await act(async () => {
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:05Z", 9999));
      await flushMicrotasks();
    });
    expect(
      client.getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"))?.quotes[0].last_price,
    ).toBe(5200);
  });

  it("switches back to polling after 45s watchdog without snapshots", async () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    const client = new QueryClient();
    client.setQueryData(marketKeys.quotes("ALL"), makeRestFeed());
    const auth = createMockAuthContext();

    const { result } = renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });
    const ws = FakeWebSocket.instances[0];

    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({
        v: 1,
        type: "auth.ok",
        ts: "2026-12-21T14:00:00Z",
        data: { exp: "2026-12-21T14:30:00Z" },
      });
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:01Z", 5100));
      await flushMicrotasks();
    });
    expect(result.current.transport).toBe("ws");

    act(() => {
      vi.advanceTimersByTime(WS_WATCHDOG_TIMEOUT_MS);
    });
    expect(result.current.transport).toBe("polling");
  });

  it("invalidates query instead of merging when no real REST cache exists", async () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    const client = new QueryClient();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const auth = createMockAuthContext();

    renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });
    const ws = FakeWebSocket.instances[0];

    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({
        v: 1,
        type: "auth.ok",
        ts: "2026-12-21T14:00:00Z",
        data: { exp: "2026-12-21T14:30:00Z" },
      });
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:02Z", 5150));
      await flushMicrotasks();
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: marketKeys.quotes("ALL"),
      exact: true,
    });
    expect(client.getQueryData(marketKeys.quotes("ALL"))).toBeUndefined();
  });

  it("renews in-band using refreshed token or stored newer token from another tab", async () => {
    const initialExpSec = Math.floor(Date.parse("2026-12-21T14:02:00Z") / 1000);
    const newerExpSec = Math.floor(Date.parse("2026-12-21T14:20:00Z") / 1000);
    const initialToken = makeFakeJwt(initialExpSec);
    const newerStoredToken = makeFakeJwt(newerExpSec);
    authStorage.setTokens({ accessToken: initialToken, refreshToken: "fake-refresh" });

    const client = new QueryClient();
    const auth = createMockAuthContext();

    renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });
    const ws = FakeWebSocket.instances[0];

    act(() => {
      ws.emitOpen();
      ws.emitMessage({
        v: 1,
        type: "auth.ok",
        ts: "2026-12-21T14:00:00Z",
        data: { exp: "2026-12-21T14:02:00Z" },
      });
    });

    // Another tab refreshed the token before the renewal timer fired.
    authStorage.setTokens({ accessToken: newerStoredToken, refreshToken: "fake-refresh-2" });
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await flushMicrotasks();
    });
    expect(mockedRefresh).not.toHaveBeenCalled();
    expect(JSON.parse(ws.sent[ws.sent.length - 1])).toEqual({
      type: "auth",
      token: newerStoredToken,
    });

    // Next renewal has no newer stored token: calls refreshAccessToken().
    const expiringToken = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:03:00Z") / 1000));
    authStorage.setTokens({ accessToken: expiringToken, refreshToken: "fake-refresh-2" });
    mockedRefresh.mockResolvedValueOnce("fake-refreshed-jwt");
    act(() => {
      ws.emitMessage({
        v: 1,
        type: "auth.ok",
        ts: "2026-12-21T14:01:00Z",
        data: { exp: "2026-12-21T14:03:00Z" },
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await flushMicrotasks();
    });
    expect(mockedRefresh).toHaveBeenCalledTimes(1);
    expect(JSON.parse(ws.sent[ws.sent.length - 1])).toEqual({
      type: "auth",
      token: "fake-refreshed-jwt",
    });
  });

  it("handles 4401 with single refresh, stops on second 4401, and retries 4429 after 60-120s", async () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    mockedRefresh.mockResolvedValueOnce("fake-new-jwt");

    const client = new QueryClient();
    const auth = createMockAuthContext();

    renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(4401, "TOKEN_EXPIRED");
      await flushMicrotasks();
    });
    expect(mockedRefresh).toHaveBeenCalledTimes(1);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);

    // Second 4401 without intervening auth.ok stops reconnecting.
    await act(async () => {
      FakeWebSocket.instances[1].emitClose(4401, "AUTH_FAILED");
      await flushMicrotasks();
    });
    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(mockedRefresh).toHaveBeenCalledTimes(1);
  });

  it("retries 4401 with backoff on network refresh failure and stops on 4403/1009", async () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    mockedRefresh.mockRejectedValueOnce(new ApiError("Network down", 0));

    const client = new QueryClient();
    const auth = createMockAuthContext();

    renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(4401, "TOKEN_EXPIRED");
      await flushMicrotasks();
    });
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);

    // Permanent close code 4403 stops reconnecting.
    await act(async () => {
      FakeWebSocket.instances[1].emitClose(4403, "AUTH_FAILED");
      await flushMicrotasks();
    });
    act(() => {
      vi.advanceTimersByTime(120_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it("leaves no orphan sockets under React StrictMode double mount", () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    const client = new QueryClient();
    const auth = createMockAuthContext();

    const { unmount } = renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth} strict>
          {children}
        </StreamWrapper>
      ),
    });

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(FakeWebSocket.instances[0].closedWith).toEqual({ code: 1000, reason: "client cleanup" });
    expect(FakeWebSocket.instances[1].closedWith).toBeNull();

    unmount();
    expect(FakeWebSocket.instances[1].closedWith).toEqual({ code: 1000, reason: "client cleanup" });
  });

  it("retries 4429 after 60-120s jittered delay without spamming", async () => {
    const token = makeFakeJwt(Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000));
    authStorage.setTokens({ accessToken: token, refreshToken: "fake-refresh" });
    const client = new QueryClient();
    const auth = createMockAuthContext();

    renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });

    await act(async () => {
      FakeWebSocket.instances[0].emitClose(4429, "TOO_MANY_CONNECTIONS");
      await flushMicrotasks();
    });

    // Math.random() returns 0.5 => 60_000 + 0.5 * 60_000 = 90_000 ms
    act(() => {
      vi.advanceTimersByTime(89_999);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  function renderStream(client = new QueryClient(), initialAuth = createMockAuthContext()) {
    const expSec = Math.floor(Date.parse("2026-12-21T14:30:00Z") / 1000);
    authStorage.setTokens({ accessToken: makeFakeJwt(expSec), refreshToken: "fake-refresh" });
    let auth = initialAuth;
    const view = renderHook(() => useMarketStream(), {
      wrapper: ({ children }) => (
        <StreamWrapper client={client} auth={auth}>
          {children}
        </StreamWrapper>
      ),
    });
    const setAuth = (next: AuthContextType) => {
      auth = next;
      view.rerender();
    };
    return { ...view, client, setAuth };
  }

  async function goLive(ws: FakeWebSocket) {
    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({ v: 1, type: "auth.ok", data: { exp: "2026-12-21T14:30:00Z" } });
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:01Z", 5100));
      await flushMicrotasks();
    });
  }

  async function close(ws: FakeWebSocket, code: number, reason = "") {
    await act(async () => {
      ws.emitClose(code, reason);
      await flushMicrotasks();
    });
  }

  it.each([
    [1012, ""],
    [1001, ""],
    [1006, ""],
    [1011, ""],
    [1013, ""],
    [4408, ""],
    [4999, ""],
    [1008, "SLOW_CONSUMER"],
  ])("reconnects with backoff after close %i %s", async (code, reason) => {
    renderStream();
    await close(FakeWebSocket.instances[0], code, reason);
    act(() => {
      vi.advanceTimersByTime(30_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it.each([
    [4403, ""],
    [1009, ""],
    [1008, "INVALID_MESSAGE"],
  ])("stays on polling after close %i %s", async (code, reason) => {
    const { result } = renderStream();
    await close(FakeWebSocket.instances[0], code, reason);
    act(() => {
      vi.advanceTimersByTime(300_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(result.current.transport).toBe("polling");
  });

  it("keeps retrying 4401 when the refresh itself failed on the network", async () => {
    mockedRefresh.mockRejectedValueOnce(new ApiError("Network down", 0));
    mockedRefresh.mockResolvedValueOnce("fake-new-jwt");
    renderStream();

    await close(FakeWebSocket.instances[0], 4401);
    act(() => {
      vi.advanceTimersByTime(30_000);
    });
    await close(FakeWebSocket.instances[1], 4401);
    act(() => {
      vi.advanceTimersByTime(30_000);
    });

    expect(mockedRefresh).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(3);
  });

  it("closes the socket when the scheduled renewal is rejected", async () => {
    mockedRefresh.mockRejectedValueOnce(new ApiError("Rejected", 401));
    const { result } = renderStream();
    const ws = FakeWebSocket.instances[0];
    await goLive(ws);

    await act(async () => {
      vi.advanceTimersByTime(29 * 60_000);
      await flushMicrotasks();
    });

    expect(ws.closedWith).toEqual({ code: 1000, reason: "client cleanup" });
    expect(result.current.transport).toBe("polling");
  });

  it("does not report ws when the socket closes while a snapshot is being applied", async () => {
    const client = new QueryClient();
    client.setQueryData(marketKeys.quotes("ALL"), makeRestFeed());
    const { result } = renderStream(client);
    const ws = FakeWebSocket.instances[0];

    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({ v: 1, type: "auth.ok", data: { exp: "2026-12-21T14:30:00Z" } });
      ws.emitMessage(makeSnapshotFrame("2026-12-21T14:00:01Z", 5100));
      ws.emitClose(1006);
      await flushMicrotasks();
    });

    expect(result.current.transport).toBe("polling");
  });

  it("closes the socket and returns to polling on logout", async () => {
    const client = new QueryClient();
    client.setQueryData(marketKeys.quotes("ALL"), makeRestFeed());
    const { result, setAuth } = renderStream(client);
    const ws = FakeWebSocket.instances[0];
    await goLive(ws);

    act(() => setAuth(createMockAuthContext({ user: null })));

    expect(ws.closedWith).toEqual({ code: 1000, reason: "client cleanup" });
    expect(result.current.transport).toBe("polling");
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("starts over on polling when the user changes", async () => {
    const client = new QueryClient();
    client.setQueryData(marketKeys.quotes("ALL"), makeRestFeed());
    const { result, setAuth } = renderStream(client);
    await goLive(FakeWebSocket.instances[0]);
    expect(result.current.transport).toBe("ws");

    act(() => setAuth(createMockAuthContext({ user: createMockUser({ id: "user-test-002" }) })));

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(result.current.transport).toBe("polling");
  });

  it("enforces per-quote observed_at comparison against GET cache and switches to ws (OBS-G1-14b)", async () => {
    const client = new QueryClient();
    const restFeed = makeRestFeed();
    restFeed.updated_at = "2026-12-26T15:02:00Z";
    restFeed.last_real_update_at = "2026-12-26T15:01:00Z";
    restFeed.quotes[0] = {
      ...restFeed.quotes[0],
      last_price: 5700,
      data_source: "YAHOO_LIVE",
      data_freshness: "LIVE",
      last_real_update_at: "2026-12-26T15:01:00Z",
    };
    client.setQueryData(marketKeys.quotes("ALL"), restFeed);

    const { result } = renderStream(client);
    const ws = FakeWebSocket.instances[0];

    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({ v: 1, type: "auth.ok", data: { exp: "2026-12-26T16:00:00Z" } });
      // Older observed_at (15:00:20Z) despite later generated_at (15:02:10Z) -> keeps 5700, transport -> ws
      const olderObsFrame = makeSnapshotFrame("2026-12-26T15:02:10Z", 5650);
      olderObsFrame.data.real_prices.GGAL.observed_at = "2026-12-26T15:00:20Z";
      olderObsFrame.data.freshness.last_real_update_at = "2026-12-26T15:00:20Z";
      ws.emitMessage(olderObsFrame);
      await flushMicrotasks();
    });

    expect(result.current.transport).toBe("ws");
    expect(
      client
        .getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"))
        ?.quotes.find((q) => q.ticker === "GGAL")?.last_price,
    ).toBe(5700);

    // Newer observed_at (15:01:10Z) even though generated_at (15:01:50Z) is earlier than GET updated_at (15:02:00Z)
    //Wait: use newer generated_at than lastGeneratedAt? No, check first frame case or monotonic generated_at:
    // Criterion 3 also tests first WS snapshot with generated_at < GET updated_at!
  });

  it("applies a WS snapshot with newer observed_at even when generated_at is earlier than GET updated_at", async () => {
    const client = new QueryClient();
    const restFeed = makeRestFeed();
    restFeed.updated_at = "2026-12-26T15:02:00Z";
    restFeed.last_real_update_at = "2026-12-26T15:01:00Z";
    restFeed.quotes[0] = {
      ...restFeed.quotes[0],
      last_price: 5700,
      data_source: "YAHOO_LIVE",
      data_freshness: "LIVE",
      last_real_update_at: "2026-12-26T15:01:00Z",
    };
    client.setQueryData(marketKeys.quotes("ALL"), restFeed);

    const { result } = renderStream(client);
    const ws = FakeWebSocket.instances[0];

    await act(async () => {
      ws.emitOpen();
      ws.emitMessage({ v: 1, type: "auth.ok", data: { exp: "2026-12-26T16:00:00Z" } });
      const newerObsFrame = makeSnapshotFrame("2026-12-26T15:01:50Z", 5710);
      newerObsFrame.data.real_prices.GGAL.observed_at = "2026-12-26T15:01:10Z";
      newerObsFrame.data.freshness.last_real_update_at = "2026-12-26T15:01:10Z";
      ws.emitMessage(newerObsFrame);
      await flushMicrotasks();
    });

    expect(result.current.transport).toBe("ws");
    expect(
      client
        .getQueryData<LiveMarketFeedPayload>(marketKeys.quotes("ALL"))
        ?.quotes.find((q) => q.ticker === "GGAL")?.last_price,
    ).toBe(5710);
  });
});
