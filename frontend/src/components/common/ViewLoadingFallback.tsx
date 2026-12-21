import type React from "react";

export const ViewLoadingFallback: React.FC = () => (
  <div
    role="status"
    aria-live="polite"
    aria-busy="true"
    className="min-h-[360px] w-full rounded-2xl bg-slate-900 border border-slate-800 p-8 flex flex-col items-center justify-center gap-3 text-slate-300"
  >
    <div
      className="h-6 w-6 rounded-full border-2 border-slate-700 border-t-sky-400 animate-spin"
      aria-hidden="true"
    />
    <span className="text-sm font-mono">Cargando vista...</span>
  </div>
);
