import { AlertTriangle, RefreshCw } from "lucide-react";
import React from "react";

interface ChunkErrorBoundaryProps {
  children: React.ReactNode;
}

interface ChunkErrorBoundaryState {
  hasError: boolean;
}

export class ChunkErrorBoundary extends React.Component<
  ChunkErrorBoundaryProps,
  ChunkErrorBoundaryState
> {
  constructor(props: ChunkErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError(): ChunkErrorBoundaryState {
    return { hasError: true };
  }

  componentDidCatch(error: Error, errorInfo: React.ErrorInfo) {
    console.error("ChunkErrorBoundary caught load error:", error, errorInfo);
  }

  private handleRetry = () => {
    if (typeof navigator !== "undefined" && navigator.onLine) {
      window.location.reload();
    }
  };

  render() {
    if (this.state.hasError) {
      const isOffline = typeof navigator !== "undefined" && !navigator.onLine;
      return (
        <div
          role="alert"
          className="min-h-[320px] w-full rounded-2xl bg-slate-900 border border-rose-800/60 p-8 flex flex-col items-center justify-center text-center gap-3"
        >
          <AlertTriangle className="h-7 w-7 text-rose-400" aria-hidden="true" />
          <h2 className="text-base font-semibold text-white">No se pudo cargar esta vista</h2>
          <p className="text-xs text-slate-300 max-w-md">
            {isOffline
              ? "Sin conexión a la red. Reconecte e intente nuevamente."
              : "Es posible que haya una versión más reciente disponible o una falla transitoria de red."}
          </p>
          <button
            type="button"
            onClick={this.handleRetry}
            className="mt-1 inline-flex items-center gap-2 rounded-lg bg-sky-700 hover:bg-sky-800 px-4 py-2 text-xs font-semibold text-white transition"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Reintentar</span>
          </button>
        </div>
      );
    }

    return this.props.children;
  }
}
