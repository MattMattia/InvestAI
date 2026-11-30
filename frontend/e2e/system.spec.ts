import { expect, test } from "@playwright/test";
import { mockApi, signIn } from "./support/mockApi";

// T-1.0.4: /health and /metrics go through the app origin only (no hard-coded backend URL),
// and probing them never touches the user session. All traffic is mocked: no backend needed.
// Routes registered after mockApi take precedence over its defaults.
const DIRECT_BACKEND = "http://127.0.0.1:8000/**";

test("a failing health probe never falls back to a hard-coded backend URL", async ({ page }) => {
  const directCalls: string[] = [];
  await mockApi(page);
  await page.route(DIRECT_BACKEND, (route) => {
    directCalls.push(route.request().url());
    return route.abort();
  });
  await page.route("http://localhost:5173/health", (route) => route.fulfill({ status: 503 }));
  await page.route("http://localhost:5173/metrics", (route) => route.fulfill({ status: 503 }));

  await page.goto("/");

  await expect(page.getByRole("banner").getByText("Desconectado")).toBeVisible();
  expect(directCalls).toEqual([]);
});

test("a protected metrics endpoint leaves the user session untouched", async ({ page }) => {
  const refreshCalls: string[] = [];
  const directCalls: string[] = [];
  await mockApi(page);
  await signIn(page);
  await page.route("**/api/v1/auth/refresh", (route) => {
    refreshCalls.push(route.request().url());
    return route.fulfill({ status: 401, json: {} });
  });
  await page.route("http://localhost:5173/metrics", (route) =>
    route.fulfill({ status: 401, json: {} }),
  );
  await page.route(DIRECT_BACKEND, (route) => {
    directCalls.push(route.request().url());
    return route.abort();
  });

  await page.goto("/#metrics");

  await expect(page.getByText("No se pudo conectar con el colector /metrics")).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole("banner").getByText("Online (3ms)")).toBeVisible();
  expect(directCalls).toEqual([]);
  expect(refreshCalls).toEqual([]);
  expect(await page.evaluate(() => localStorage.getItem("investai_access_token"))).toBe(
    "e2e-access",
  );
});
