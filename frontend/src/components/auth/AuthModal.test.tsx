import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AuthModal } from "@/components/auth/AuthModal";
import { ApiError } from "@/lib/apiClient";
import { renderWithProviders } from "@/test/render";

describe("AuthModal", () => {
  it("submits login credentials and closes the modal on success", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const login = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(<AuthModal isOpen onClose={onClose} />, {
      auth: { user: null, isAuthenticated: false, login },
    });

    await user.type(screen.getByLabelText("Correo Electrónico"), "trader@investai.local");
    await user.type(screen.getByLabelText("Contraseña"), "TestPass123!");
    await user.click(screen.getByRole("button", { name: "Acceder a la Plataforma" }));

    await waitFor(() => {
      expect(login).toHaveBeenCalledWith({
        email: "trader@investai.local",
        password: "TestPass123!",
      });
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("displays API error detail and validation issues when login fails", async () => {
    const user = userEvent.setup();
    const login = vi.fn().mockRejectedValue(
      new ApiError("Credenciales inválidas", 401, {
        detail: "Credenciales inválidas",
        validationErrors: [{ field: "email", issue: "Formato no válido" }],
      }),
    );

    renderWithProviders(<AuthModal isOpen onClose={vi.fn()} />, {
      auth: { user: null, isAuthenticated: false, login },
    });

    await user.type(screen.getByLabelText("Correo Electrónico"), "bad@investai.local");
    await user.type(screen.getByLabelText("Contraseña"), "TestPass123!");
    await user.click(screen.getByRole("button", { name: "Acceder a la Plataforma" }));

    expect(await screen.findByText("Credenciales inválidas")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Credenciales inválidas");
    expect(screen.getByText(/Formato no válido/)).toBeInTheDocument();
  });

  it("purges fields when switching between login and register tabs", async () => {
    const user = userEvent.setup();

    renderWithProviders(<AuthModal isOpen onClose={vi.fn()} />, {
      auth: { user: null, isAuthenticated: false },
    });

    const emailInput = screen.getByLabelText("Correo Electrónico");
    const passwordInput = screen.getByLabelText("Contraseña");

    await user.type(emailInput, "user@investai.local");
    await user.type(passwordInput, "TestPass123!");

    await user.click(screen.getByRole("button", { name: "Registrarse" }));
    expect(screen.getByLabelText("Correo Electrónico")).toHaveValue("");
    expect(screen.getByLabelText("Contraseña")).toHaveValue("");

    await user.type(screen.getByLabelText("Nombre Completo"), "Ana Tester");
    await user.click(screen.getByRole("button", { name: "Iniciar Sesión" }));
    expect(screen.getByLabelText("Correo Electrónico")).toHaveValue("");
    expect(screen.getByLabelText("Contraseña")).toHaveValue("");
  });

  it("disables registration submit while password is weak", async () => {
    const user = userEvent.setup();

    renderWithProviders(<AuthModal isOpen onClose={vi.fn()} initialMode="register" />, {
      auth: { user: null, isAuthenticated: false },
    });

    await user.type(screen.getByLabelText("Nombre Completo"), "Ana Tester");
    await user.type(screen.getByLabelText("Correo Electrónico"), "ana@investai.local");
    await user.type(screen.getByLabelText("Contraseña"), "simple");

    expect(screen.getByText("Débil")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Crear Cuenta Institucional" })).toBeDisabled();
  });

  it("enables and submits registration when password meets all rules", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const register = vi.fn().mockResolvedValue(undefined);

    renderWithProviders(<AuthModal isOpen onClose={onClose} initialMode="register" />, {
      auth: { user: null, isAuthenticated: false, register },
    });

    await user.type(screen.getByLabelText("Nombre Completo"), "Ana Tester");
    await user.selectOptions(screen.getByLabelText("Perfil de Inversor Inicial"), "AGGRESSIVE");
    await user.type(screen.getByLabelText("Correo Electrónico"), "ana@investai.local");
    await user.type(screen.getByLabelText("Contraseña"), "FakePass9!");

    expect(screen.getByText("Fuerte (Apta)")).toBeInTheDocument();
    const submitBtn = screen.getByRole("button", { name: "Crear Cuenta Institucional" });
    expect(submitBtn).toBeEnabled();
    await user.click(submitBtn);

    await waitFor(() => {
      expect(register).toHaveBeenCalledWith({
        email: "ana@investai.local",
        password: "FakePass9!",
        full_name: "Ana Tester",
        investor_profile: "AGGRESSIVE",
      });
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("populates demo credentials when clicking Usar Demo", async () => {
    const user = userEvent.setup();

    renderWithProviders(<AuthModal isOpen onClose={vi.fn()} />, {
      auth: { user: null, isAuthenticated: false },
    });

    await user.click(screen.getByRole("button", { name: "Usar Demo" }));

    expect(screen.getByLabelText("Correo Electrónico")).toHaveValue("demo@investai.com");
    expect((screen.getByLabelText("Contraseña") as HTMLInputElement).value.length).toBeGreaterThan(
      0,
    );
  });

  it("closes when clicking the close button", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    renderWithProviders(<AuthModal isOpen onClose={onClose} />, {
      auth: { user: null, isAuthenticated: false },
    });

    const closeButtons = screen.getAllByRole("button", { name: "Cerrar modal" });
    await user.click(closeButtons[closeButtons.length - 1]);

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("closes when pressing Escape", () => {
    const onClose = vi.fn();

    renderWithProviders(<AuthModal isOpen onClose={onClose} />, {
      auth: { user: null, isAuthenticated: false },
    });

    fireEvent.keyDown(window, { key: "Escape" });

    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
