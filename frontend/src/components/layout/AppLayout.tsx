/**
 * Institutional Application Layout for InvestAI Enterprise.
 * Unifies fixed Sidebar, TopHeader, UserProfileModal, and dedicated responsive scrollable viewport.
 */

import type React from "react";
import { useState } from "react";
import { UserProfileModal } from "@/components/auth/UserProfileModal";
import { type NavSection, Sidebar } from "./Sidebar";
import { TopHeader } from "./TopHeader";

interface AppLayoutProps {
  activeSection: NavSection;
  portfolioId?: string | null;
  onNavigate: (section: NavSection) => void;
  onOpenAuthModal: () => void;
  children: React.ReactNode;
}

export const AppLayout: React.FC<AppLayoutProps> = ({
  activeSection,
  portfolioId,
  onNavigate,
  onOpenAuthModal,
  children,
}) => {
  const [isProfileModalOpen, setIsProfileModalOpen] = useState<boolean>(false);
  const [isMobileMenuOpen, setIsMobileMenuOpen] = useState<boolean>(false);

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-slate-950 text-slate-100 font-sans selection:bg-sky-500 selection:text-white">
      {/* Institutional Left Sidebar (desktop) */}
      <Sidebar
        activeSection={activeSection}
        onNavigate={onNavigate}
        onOpenProfileModal={() => setIsProfileModalOpen(true)}
        onOpenAuthModal={onOpenAuthModal}
        className="hidden md:flex"
      />

      {/* Mobile Navigation Drawer */}
      {isMobileMenuOpen && (
        <div className="md:hidden fixed inset-0 z-50 flex">
          <button
            type="button"
            aria-label="Cerrar menú de navegación"
            onClick={() => setIsMobileMenuOpen(false)}
            className="fixed inset-0 bg-slate-950/75"
          />
          <Sidebar
            activeSection={activeSection}
            onNavigate={onNavigate}
            onOpenProfileModal={() => {
              setIsMobileMenuOpen(false);
              setIsProfileModalOpen(true);
            }}
            onOpenAuthModal={() => {
              setIsMobileMenuOpen(false);
              onOpenAuthModal();
            }}
            onCloseMobile={() => setIsMobileMenuOpen(false)}
            className="relative z-10 flex h-full"
          />
        </div>
      )}

      {/* Main Viewport Column */}
      <div className="flex-1 flex flex-col min-w-0 overflow-hidden">
        {/* Sticky Top Header */}
        <TopHeader
          activeSection={activeSection}
          portfolioId={portfolioId}
          onOpenAuthModal={onOpenAuthModal}
          onOpenProfileModal={() => setIsProfileModalOpen(true)}
          onOpenMobileMenu={() => setIsMobileMenuOpen(true)}
          isMobileMenuOpen={isMobileMenuOpen}
        />

        {/* Scrollable Content Body */}
        <main className="flex-1 overflow-y-auto px-4 sm:px-6 py-6 sm:py-8">
          <div className="max-w-7xl mx-auto w-full">{children}</div>
        </main>

        {/* Institutional Status Sub-Footer */}
        <footer className="h-9 border-t border-slate-800/80 bg-slate-950 px-4 sm:px-6 flex items-center justify-between text-[11px] text-slate-400 select-none">
          <div className="flex items-center gap-3 min-w-0">
            <span className="truncate">
              InvestAI Enterprise — Quantitative Portfolio &amp; Risk Engineering
            </span>
            <span className="hidden sm:inline text-slate-400">•</span>
            <span className="hidden sm:inline font-mono">Proxy /api/v1 -&gt; FastAPI 0.115</span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            <span className="font-mono">Engine: Online</span>
          </div>
        </footer>
      </div>

      {/* User Profile & RBAC Simulation Modal */}
      <UserProfileModal isOpen={isProfileModalOpen} onClose={() => setIsProfileModalOpen(false)} />
    </div>
  );
};
