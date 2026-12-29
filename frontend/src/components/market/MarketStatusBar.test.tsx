import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DataFreshnessBanner } from "@/components/market/DataFreshnessBanner";
import { MarketStatusBar } from "@/components/market/MarketStatusBar";
import { PriceFreshnessBadge } from "@/components/market/PriceFreshnessBadge";
import type { MarketStatusInfo } from "@/types/api";

function makeStatus(isOpen: boolean): MarketStatusInfo {
  return {
    is_open: isOpen,
    market_name: "BYMA — Bolsas y Mercados Argentinos",
    timezone: "America/Argentina/Buenos_Aires (ART / UTC-3)",
    current_time: "22:30:00 ART",
    next_change: "Apertura próximo día hábil a las 10:30 ART",
    message: isOpen ? "Rueda en curso" : "Mercado cerrado",
  };
}

describe("MarketStatusBar, DataFreshnessBanner & PriceFreshnessBadge (L-09)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-27T01:30:00Z")); // 22:30:00 ART
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("Criterion 5: closed market with healthy LIVE or DELAYED source shows verified close, zero alerts, and no after-hours copy", () => {
    for (const dataFreshness of ["LIVE", "DELAYED"] as const) {
      const { unmount } = render(
        <>
          <MarketStatusBar
            status={makeStatus(false)}
            onRefresh={vi.fn()}
            dataFreshness={dataFreshness}
            fxDataFreshness="LIVE"
            cclRate={1751.3}
            mepRate={1700.5}
            isDegraded={false}
            isOffline={false}
            hasRealQuotes={true}
          />
          <DataFreshnessBanner
            dataFreshness={dataFreshness}
            lastRealUpdateAt="2026-12-27T01:25:00Z"
            ageSeconds={300}
            fxDataFreshness="LIVE"
            fxLastRealUpdateAt="2026-12-27T01:29:00Z"
            isMarketOpen={false}
            isDegraded={false}
            isOffline={false}
            hasRealQuotes={true}
          />
        </>,
      );

      expect(screen.getByText("MERCADO CERRADO")).toBeInTheDocument();
      expect(screen.getByText("ÚLTIMO CIERRE VERIFICADO")).toBeInTheDocument();
      expect(screen.queryByText(/AFTER-HOURS/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/MODO CONTINUO/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/Demorado/i)).not.toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
      expect(screen.getByText("22:30:00 ART")).toBeInTheDocument();
      unmount();
    }
  });

  it("Criterion 5 (FX STALE while closed): keeps CCL/MEP alert without marking healthy close as delayed", () => {
    render(
      <DataFreshnessBanner
        dataFreshness="DELAYED"
        lastRealUpdateAt="2026-12-27T01:25:00Z"
        ageSeconds={300}
        fxDataFreshness="STALE"
        fxLastRealUpdateAt="2026-12-27T01:00:00Z"
        isMarketOpen={false}
        isDegraded={false}
        isOffline={false}
        hasRealQuotes={true}
      />,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/Tipo de cambio CCL\/MEP desactualizado/);
    expect(alert).not.toHaveTextContent(/Datos demorados/);
  });

  it("Criterion 6: closed market with STALE or degraded source shows FUENTE NO DISPONIBLE and alert", () => {
    for (const scenario of [
      { dataFreshness: "STALE" as const, isDegraded: false },
      { dataFreshness: "LIVE" as const, isDegraded: true },
    ]) {
      const { unmount } = render(
        <>
          <MarketStatusBar
            status={makeStatus(false)}
            onRefresh={vi.fn()}
            dataFreshness={scenario.dataFreshness}
            fxDataFreshness="LIVE"
            cclRate={1751.3}
            mepRate={1700.5}
            isDegraded={scenario.isDegraded}
            isOffline={false}
            hasRealQuotes={true}
          />
          <DataFreshnessBanner
            dataFreshness={scenario.dataFreshness}
            lastRealUpdateAt="2026-12-27T01:10:00Z"
            ageSeconds={1200}
            fxDataFreshness="LIVE"
            fxLastRealUpdateAt="2026-12-27T01:29:00Z"
            isMarketOpen={false}
            isDegraded={scenario.isDegraded}
            isOffline={false}
            hasRealQuotes={true}
          />
        </>,
      );

      expect(screen.getByText("MERCADO CERRADO")).toBeInTheDocument();
      expect(screen.getByText("FUENTE NO DISPONIBLE")).toBeInTheDocument();
      expect(screen.queryByText("ÚLTIMO CIERRE VERIFICADO")).not.toBeInTheDocument();
      const alert = screen.getByRole("alert");
      expect(alert).toHaveTextContent(/Fuente de cotizaciones caída o sin respuesta/);
      unmount();
    }
  });

  it("open market preserves LIVE and DELAYED badges and delayed status banner", () => {
    const { rerender } = render(
      <>
        <MarketStatusBar
          status={makeStatus(true)}
          onRefresh={vi.fn()}
          dataFreshness="LIVE"
          fxDataFreshness="LIVE"
          hasRealQuotes={true}
        />
        <DataFreshnessBanner
          dataFreshness="LIVE"
          lastRealUpdateAt="2026-12-27T01:29:50Z"
          ageSeconds={10}
          fxDataFreshness="LIVE"
          isMarketOpen={true}
          hasRealQuotes={true}
        />
      </>,
    );

    expect(screen.getByText("MERCADO ABIERTO")).toBeInTheDocument();
    expect(screen.getByText("COTIZACIONES EN VIVO (AUTO-SYNC 5s)")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    rerender(
      <>
        <MarketStatusBar
          status={makeStatus(true)}
          onRefresh={vi.fn()}
          dataFreshness="DELAYED"
          fxDataFreshness="LIVE"
          hasRealQuotes={true}
        />
        <DataFreshnessBanner
          dataFreshness="DELAYED"
          lastRealUpdateAt="2026-12-27T01:28:00Z"
          ageSeconds={120}
          fxDataFreshness="LIVE"
          isMarketOpen={true}
          hasRealQuotes={true}
        />
      </>,
    );

    expect(screen.getByText("COTIZACIONES DEMORADAS (AUTO-SYNC 5s)")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(/Datos demorados: última cotización real/);
  });

  it("preserves exact legacy behavior for DataFreshnessBanner and PriceFreshnessBadge when called from portfolio views without new props", () => {
    const { rerender } = render(
      <>
        <DataFreshnessBanner
          dataFreshness="STALE"
          lastRealUpdateAt="2026-12-27T01:10:00Z"
          ageSeconds={1200}
          fxDataFreshness="LIVE"
        />
        <PriceFreshnessBadge dataFreshness="STALE" priceIsReal={false} />
        <PriceFreshnessBadge
          dataFreshness="STALE"
          priceIsReal={true}
          lastRealUpdateAt="2026-12-27T01:10:00Z"
        />
        <PriceFreshnessBadge dataFreshness="DELAYED" priceIsReal={true} />
      </>,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Datos desactualizados: última cotización real hace 20 min.",
    );
    expect(screen.getByRole("img", { name: "Sin cotización real vigente" })).toHaveTextContent(
      "Sin precio real",
    );
    expect(screen.getByRole("img", { name: "Cotización desactualizada" })).toHaveTextContent(
      "Desactualizado",
    );
    expect(screen.getByRole("img", { name: "Cotización demorada" })).toHaveTextContent("Demorado");

    rerender(
      <DataFreshnessBanner
        dataFreshness="DELAYED"
        lastRealUpdateAt="2026-12-27T01:28:00Z"
        ageSeconds={120}
        fxDataFreshness="LIVE"
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Datos demorados: última cotización real hace 2 min.",
    );
  });
});
