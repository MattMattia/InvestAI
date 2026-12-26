import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CreatePortfolioModal } from "@/components/portfolios/CreatePortfolioModal";
import { ApiError } from "@/lib/apiClient";
import { portfolioService } from "@/services/portfolioService";
import { renderWithProviders } from "@/test/render";
import type { Portfolio } from "@/types/api";

vi.mock("@/services/portfolioService", () => ({
  portfolioService: {
    getPortfolios: vi.fn(),
    getPortfolioById: vi.fn(),
    createPortfolio: vi.fn(),
    simulateRebalance: vi.fn(),
    getPortfolioSnapshots: vi.fn(),
    triggerAuditSnapshot: vi.fn(),
    updatePortfolio: vi.fn(),
    deletePortfolio: vi.fn(),
  },
}));

const mockedCreatePortfolio = vi.mocked(portfolioService.createPortfolio);

const createdPortfolio: Portfolio = {
  id: "pf-created-001",
  user_id: "user-test-001",
  name: "Cartera Test",
  investor_profile: "MODERATE",
  cash_balance_ars: 100000,
  cash_balance_usd: 500,
};

describe("CreatePortfolioModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows validation error when submitting a whitespace-only name", async () => {
    const user = userEvent.setup();

    renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "   ");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));

    expect(
      await screen.findByText("Por favor ingrese un nombre para la cartera."),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Por favor ingrese un nombre para la cartera.",
    );
    expect(mockedCreatePortfolio).not.toHaveBeenCalled();
  });

  it("sends initial ARS and USD cash balances on submit", async () => {
    const user = userEvent.setup();
    mockedCreatePortfolio.mockResolvedValueOnce(createdPortfolio);

    renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Tesorería Mixta");
    const arsInput = screen.getByLabelText(/Saldo Inicial ARS/);
    const usdInput = screen.getByLabelText(/Saldo Inicial USD/);
    await user.clear(arsInput);
    await user.type(arsInput, "250000");
    await user.clear(usdInput);
    await user.type(usdInput, "1200");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));

    await waitFor(() => {
      expect(mockedCreatePortfolio).toHaveBeenCalledWith(
        {
          name: "Tesorería Mixta",
          investor_profile: "MODERATE",
          cash_balance_ars: "250000",
          cash_balance_usd: "1200",
        },
        expect.any(String),
      );
    });
  });

  it("submits the selected investor profile", async () => {
    const user = userEvent.setup();
    mockedCreatePortfolio.mockResolvedValueOnce(createdPortfolio);

    renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Crecimiento");
    await user.click(screen.getByRole("button", { name: "AGGRESSIVE" }));
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));

    await waitFor(() => {
      expect(mockedCreatePortfolio).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "Crecimiento",
          investor_profile: "AGGRESSIVE",
        }),
        expect.any(String),
      );
    });
  });

  it("calls onClose after creating the portfolio successfully", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    mockedCreatePortfolio.mockResolvedValueOnce(createdPortfolio);

    renderWithProviders(<CreatePortfolioModal isOpen onClose={onClose} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Renta Fija");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  it("renders 422 validation errors returned by the API", async () => {
    const user = userEvent.setup();
    mockedCreatePortfolio.mockRejectedValueOnce(
      new ApiError("Error de validación", 422, {
        detail: "Error de validación",
        validationErrors: [{ field: "cash_balance_ars", issue: "Debe ser mayor o igual a cero" }],
      }),
    );

    renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Cartera Inválida");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));

    expect(await screen.findByText("Error de validación")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Error de validación");
    expect(screen.getByText("cash_balance_ars: Debe ser mayor o igual a cero")).toBeInTheDocument();
  });

  it("resets form fields and errors when closed and reopened", async () => {
    const user = userEvent.setup();
    const { rerender } = renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "   ");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    expect(
      await screen.findByText("Por favor ingrese un nombre para la cartera."),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Nombre de la Cartera *"), {
      target: { value: "Temporal" },
    });
    const arsInput = screen.getByLabelText(/Saldo Inicial ARS/);
    await user.clear(arsInput);
    await user.type(arsInput, "999");

    rerender(<CreatePortfolioModal isOpen={false} onClose={vi.fn()} />);
    rerender(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    expect(screen.getByLabelText("Nombre de la Cartera *")).toHaveValue("");
    expect(screen.getByLabelText(/Saldo Inicial ARS/)).toHaveValue(0);
    expect(
      screen.queryByText("Por favor ingrese un nombre para la cartera."),
    ).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Cerrar modal" })).toHaveLength(2);
  });

  it("Criterion 7: reuses Idempotency-Key on retry after failure, rotates on field change or after success", async () => {
    const user = userEvent.setup();
    mockedCreatePortfolio
      .mockRejectedValueOnce(new ApiError("Network error", 0))
      .mockResolvedValueOnce(createdPortfolio)
      .mockResolvedValueOnce(createdPortfolio);

    const { rerender } = renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Cartera Retry");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    expect(await screen.findByText("Network error")).toBeInTheDocument();

    // Retry without changes -> same key
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    await waitFor(() => expect(mockedCreatePortfolio).toHaveBeenCalledTimes(2));

    const firstKey = mockedCreatePortfolio.mock.calls[0]?.[1];
    const retryKey = mockedCreatePortfolio.mock.calls[1]?.[1];
    expect(firstKey).toBeTruthy();
    expect(retryKey).toBe(firstKey);

    // Reopen after confirmed creation -> new key
    rerender(<CreatePortfolioModal isOpen={false} onClose={vi.fn()} />);
    rerender(<CreatePortfolioModal isOpen onClose={vi.fn()} />);
    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Cartera Retry");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    await waitFor(() => expect(mockedCreatePortfolio).toHaveBeenCalledTimes(3));

    const afterSuccessKey = mockedCreatePortfolio.mock.calls[2]?.[1];
    expect(afterSuccessKey).toBeTruthy();
    expect(afterSuccessKey).not.toBe(firstKey);
  });

  it("Criterion 7: rotates Idempotency-Key when a field changes after a failed attempt", async () => {
    const user = userEvent.setup();
    mockedCreatePortfolio
      .mockRejectedValueOnce(new ApiError("Timeout", 0))
      .mockResolvedValueOnce(createdPortfolio);

    renderWithProviders(<CreatePortfolioModal isOpen onClose={vi.fn()} />);

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "Cartera A");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    expect(await screen.findByText("Timeout")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Nombre de la Cartera *"), "2");
    await user.click(screen.getByRole("button", { name: "Crear Portafolio" }));
    await waitFor(() => expect(mockedCreatePortfolio).toHaveBeenCalledTimes(2));

    const firstKey = mockedCreatePortfolio.mock.calls[0]?.[1];
    const modifiedKey = mockedCreatePortfolio.mock.calls[1]?.[1];
    expect(firstKey).toBeTruthy();
    expect(modifiedKey).toBeTruthy();
    expect(modifiedKey).not.toBe(firstKey);
  });
});
