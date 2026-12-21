/**
 * InvestAI Enterprise — Main Application Shell.
 * Hosts URL-first institutional navigation, AppLayout with Sidebar and TopHeader,
 * and lazy-loaded domain views wrapped in ChunkErrorBoundary + Suspense.
 */

import type React from "react";
import { lazy, Suspense, useState } from "react";
import { AuthModal } from "@/components/auth/AuthModal";
import { ChunkErrorBoundary } from "@/components/common/ChunkErrorBoundary";
import { ViewLoadingFallback } from "@/components/common/ViewLoadingFallback";
import { AppLayout } from "@/components/layout/AppLayout";
import { useHashRoute } from "@/lib/navigation";

const PortfoliosView = lazy(() =>
  import("@/components/portfolios/PortfoliosView").then((m) => ({ default: m.PortfoliosView })),
);
const PortfolioDetailView = lazy(() =>
  import("@/components/portfolios/PortfolioDetailView").then((m) => ({
    default: m.PortfolioDetailView,
  })),
);
const MarketDataView = lazy(() =>
  import("@/components/market/MarketDataView").then((m) => ({ default: m.MarketDataView })),
);
const IngestionView = lazy(() =>
  import("@/components/ingestion/IngestionView").then((m) => ({ default: m.IngestionView })),
);
const HealthView = lazy(() =>
  import("@/components/system/HealthView").then((m) => ({ default: m.HealthView })),
);
const MetricsView = lazy(() =>
  import("@/components/system/MetricsView").then((m) => ({ default: m.MetricsView })),
);

export const App: React.FC = () => {
  const {
    section: activeSection,
    portfolioId,
    navigateToSection,
    navigateToPortfolioDetail,
  } = useHashRoute();

  const [isAuthModalOpen, setIsAuthModalOpen] = useState<boolean>(false);

  return (
    <AppLayout
      activeSection={activeSection}
      portfolioId={portfolioId}
      onNavigate={navigateToSection}
      onOpenAuthModal={() => setIsAuthModalOpen(true)}
    >
      <ChunkErrorBoundary key={activeSection}>
        <Suspense fallback={<ViewLoadingFallback />}>
          {activeSection === "portfolios" &&
            (portfolioId ? (
              <PortfolioDetailView portfolioId={portfolioId} />
            ) : (
              <PortfoliosView
                onOpenAuthModal={() => setIsAuthModalOpen(true)}
                onSelectPortfolio={(p) => navigateToPortfolioDetail(p.id)}
              />
            ))}

          {activeSection === "health" && <HealthView />}

          {activeSection === "metrics" && <MetricsView />}

          {activeSection === "ingestion" && <IngestionView />}

          {activeSection === "market" && <MarketDataView />}
        </Suspense>
      </ChunkErrorBoundary>

      <AuthModal isOpen={isAuthModalOpen} onClose={() => setIsAuthModalOpen(false)} />
    </AppLayout>
  );
};
