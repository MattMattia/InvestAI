import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type RenderOptions, render } from "@testing-library/react";
import type React from "react";
import { vi } from "vitest";
import { AuthContext, type AuthContextType } from "@/context/AuthContext";
import type { User } from "@/types/api";

export const createMockUser = (overrides: Partial<User> = {}): User => ({
  id: "user-test-001",
  email: "tester@investai.local",
  full_name: "Ana Tester",
  role: "TRADER",
  is_active: true,
  created_at: "2026-01-01T12:00:00Z",
  updated_at: "2026-01-01T12:00:00Z",
  investor_profile: "MODERATE",
  ...overrides,
});

export const createMockAuthContext = (
  overrides: Partial<AuthContextType> = {},
): AuthContextType => {
  const user = overrides.user === undefined ? createMockUser() : overrides.user;
  const role = user?.role;
  return {
    user,
    isAuthenticated: Boolean(user),
    isLoading: false,
    isAdmin: role === "ADMIN",
    isTrader: role === "TRADER",
    isViewer: role === "VIEWER",
    login: vi.fn().mockResolvedValue(undefined),
    register: vi.fn().mockResolvedValue(undefined),
    updateUserProfile: vi.fn().mockResolvedValue(user ?? createMockUser()),
    logout: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  };
};

interface TestProvidersProps {
  client: QueryClient;
  authValue: AuthContextType;
  children: React.ReactNode;
}

function TestProviders({ client, authValue, children }: TestProvidersProps) {
  return (
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={authValue}>{children}</AuthContext.Provider>
    </QueryClientProvider>
  );
}

interface RenderWithProvidersOptions extends Omit<RenderOptions, "wrapper"> {
  auth?: Partial<AuthContextType>;
  queryClient?: QueryClient;
}

export function renderWithProviders(
  ui: React.ReactElement,
  { auth, queryClient, ...renderOptions }: RenderWithProvidersOptions = {},
) {
  const client =
    queryClient ??
    new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  const authValue = createMockAuthContext(auth);

  const result = render(
    <TestProviders client={client} authValue={authValue}>
      {ui}
    </TestProviders>,
    renderOptions,
  );

  return {
    ...result,
    rerender: (nextUi: React.ReactElement) =>
      result.rerender(
        <TestProviders client={client} authValue={authValue}>
          {nextUi}
        </TestProviders>,
      ),
    queryClient: client,
    authValue,
  };
}
