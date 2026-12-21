import axios, { AxiosError, AxiosHeaders } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { refreshAccessToken } from "@/lib/apiClient";
import { authStorage } from "@/lib/authStorage";

function makeAxiosError(status: number | undefined): AxiosError {
  const err = new AxiosError("refresh failed");
  if (status !== undefined) {
    err.response = {
      status,
      statusText: "Error",
      headers: {},
      config: { headers: new AxiosHeaders() },
      data: { detail: "rejected" },
    };
  }
  return err;
}

describe("refreshAccessToken", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shares a single in-flight POST for concurrent refresh callers", async () => {
    authStorage.setTokens({
      accessToken: "fake-old-access",
      refreshToken: "fake-old-refresh",
    });

    let resolvePost!: (value: unknown) => void;
    const postSpy = vi.spyOn(axios, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const p1 = refreshAccessToken();
    const p2 = refreshAccessToken();
    const p3 = refreshAccessToken();

    resolvePost({
      data: {
        data: {
          access_token: "fake-new-access",
          refresh_token: "fake-new-refresh",
        },
      },
    });

    const results = await Promise.all([p1, p2, p3]);
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(results).toEqual(["fake-new-access", "fake-new-access", "fake-new-access"]);
    expect(authStorage.getAccessToken()).toBe("fake-new-access");
    expect(authStorage.getRefreshToken()).toBe("fake-new-refresh");
  });

  it("preserves stored session tokens on network errors, 429, and 5xx", async () => {
    for (const status of [undefined, 429, 500, 503]) {
      authStorage.setTokens({
        accessToken: "fake-keep-access",
        refreshToken: "fake-keep-refresh",
      });
      vi.spyOn(axios, "post").mockRejectedValueOnce(makeAxiosError(status));

      await expect(refreshAccessToken()).rejects.toThrow();
      expect(authStorage.getAccessToken()).toBe("fake-keep-access");
      expect(authStorage.getRefreshToken()).toBe("fake-keep-refresh");
    }
  });

  it("clears stored session tokens on 401 and 403 from /auth/refresh", async () => {
    for (const status of [401, 403]) {
      authStorage.setTokens({
        accessToken: "fake-expired-access",
        refreshToken: "fake-expired-refresh",
      });
      vi.spyOn(axios, "post").mockRejectedValueOnce(makeAxiosError(status));

      await expect(refreshAccessToken()).rejects.toThrow();
      expect(authStorage.getAccessToken()).toBeNull();
      expect(authStorage.getRefreshToken()).toBeNull();
    }
  });

  it("discards refresh result if the stored refresh token changed or cleared in flight", async () => {
    authStorage.setTokens({
      accessToken: "fake-tab1-access",
      refreshToken: "fake-tab1-refresh",
    });

    let resolvePost!: (value: unknown) => void;
    vi.spyOn(axios, "post").mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const refreshPromise = refreshAccessToken();
    // Simulate logout in another tab while the refresh request is in flight.
    authStorage.clearTokens();

    resolvePost({
      data: {
        data: {
          access_token: "fake-stale-access",
          refresh_token: "fake-stale-refresh",
        },
      },
    });

    await expect(refreshPromise).rejects.toThrow("Session changed during token refresh.");
    expect(authStorage.getAccessToken()).toBeNull();
    expect(authStorage.getRefreshToken()).toBeNull();
  });

  it("keeps a newer session when the server rejects a superseded refresh token", async () => {
    authStorage.setTokens({ accessToken: "fake-access-1", refreshToken: "fake-refresh-1" });
    let rejectPost!: (reason: unknown) => void;
    vi.spyOn(axios, "post").mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectPost = reject;
        }),
    );

    const refreshPromise = refreshAccessToken();
    // Another tab rotated the tokens while this request was in flight.
    authStorage.setTokens({ accessToken: "fake-access-2", refreshToken: "fake-refresh-2" });
    rejectPost(makeAxiosError(401));

    await expect(refreshPromise).rejects.toThrow();
    expect(authStorage.getRefreshToken()).toBe("fake-refresh-2");
  });

  it("bounds the refresh request so queued callers always settle", async () => {
    authStorage.setTokens({ accessToken: "fake-access", refreshToken: "fake-refresh" });
    const postSpy = vi.spyOn(axios, "post").mockRejectedValueOnce(makeAxiosError(undefined));

    await expect(refreshAccessToken()).rejects.toThrow();
    expect(postSpy.mock.calls[0][2]?.timeout).toBeGreaterThan(0);
  });
});
