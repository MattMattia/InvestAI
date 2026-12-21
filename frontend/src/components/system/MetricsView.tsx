import { Activity, BarChart3, Cpu, RefreshCw, ShieldCheck, Terminal, Zap } from "lucide-react";
import type React from "react";
import { useId, useMemo, useState } from "react";
import { useSystemMetrics } from "@/hooks/useSystem";
import { parsePrometheusPayload } from "./prometheusParser";

// Raw OpenMetrics output repeats lines (blank ones at least): key = text + occurrence number.
function withUniqueKeys(lines: string[]): { key: string; line: string }[] {
  const seen = new Map<string, number>();
  return lines.map((line) => {
    const occurrence = seen.get(line) ?? 0;
    seen.set(line, occurrence + 1);
    return { key: `${line}#${occurrence}`, line };
  });
}

export const MetricsView: React.FC = () => {
  const [metricsFilter, setMetricsFilter] = useState<string>("");
  const [showRawMetrics, setShowRawMetrics] = useState<boolean>(false);
  const metricsFilterId = useId();
  const metricsQuery = useSystemMetrics(true);

  const parsedMetrics = useMemo(
    () => parsePrometheusPayload(metricsQuery.data || ""),
    [metricsQuery.data],
  );

  const filteredSamples = useMemo(() => {
    if (!metricsFilter.trim()) {
      return parsedMetrics.samples.filter(
        (s) => !s.name.endsWith("_bucket") && !s.name.endsWith("_created"),
      );
    }
    const q = metricsFilter.toLowerCase();
    return parsedMetrics.samples.filter(
      (s) =>
        s.name.toLowerCase().includes(q) ||
        s.labels.toLowerCase().includes(q) ||
        (s.help && s.help.toLowerCase().includes(q)),
    );
  }, [parsedMetrics.samples, metricsFilter]);

  const filteredRawLines = useMemo(() => {
    const lines = metricsFilter.trim()
      ? parsedMetrics.rawLines.filter((line) =>
          line.toLowerCase().includes(metricsFilter.toLowerCase()),
        )
      : parsedMetrics.rawLines.slice(0, 150);
    return withUniqueKeys(lines);
  }, [parsedMetrics.rawLines, metricsFilter]);

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold tracking-tight text-white flex items-center gap-2">
            <BarChart3 className="h-5 w-5 text-sky-400" />
            Telemetría Operativa RED & Solvers Cuantitativos (/metrics)
          </h2>
          <p className="text-xs text-slate-400 mt-1">
            Monitoreo Prometheus en tiempo real: Tasa de peticiones (Rate), Errores (Errors),
            Latencia (Duration) y motores matemáticos
          </p>
        </div>

        <div className="flex items-center gap-3">
          <label htmlFor={metricsFilterId} className="sr-only">
            Filtrar series de métricas
          </label>
          <input
            id={metricsFilterId}
            type="text"
            placeholder="Filtrar serie o etiqueta..."
            value={metricsFilter}
            onChange={(e) => setMetricsFilter(e.target.value)}
            className="px-3 py-1.5 rounded-lg bg-slate-900 border border-slate-700 text-xs text-slate-200 placeholder-slate-500 focus:outline-none focus:border-sky-500"
          />
          <button
            type="button"
            onClick={() => metricsQuery.refetch()}
            disabled={metricsQuery.isFetching}
            className="py-1.5 px-3.5 rounded-lg bg-sky-700 hover:bg-sky-800 text-xs font-semibold text-white flex items-center gap-1.5 transition shadow"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${metricsQuery.isFetching ? "animate-spin" : ""}`} />
            Refrescar
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div className="p-4 rounded-xl bg-slate-900 border border-slate-800 shadow-lg">
          <div className="flex items-center justify-between text-xs text-slate-400 mb-1">
            <span>Peticiones HTTP (Rate)</span>
            <Activity className="h-4 w-4 text-sky-400" />
          </div>
          <div className="text-2xl font-bold font-mono text-white">
            {parsedMetrics.totalHttpRequests}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">Tráfico acumulado en endpoints API</div>
        </div>

        <div className="p-4 rounded-xl bg-slate-900 border border-slate-800 shadow-lg">
          <div className="flex items-center justify-between text-xs text-slate-400 mb-1">
            <span>Latencia Media HTTP</span>
            <Zap className="h-4 w-4 text-amber-400" />
          </div>
          <div className="text-2xl font-bold font-mono text-sky-400">
            {parsedMetrics.avgLatencyMs.toFixed(2)} ms
          </div>
          <div className="text-[11px] text-slate-400 mt-1">Tiempo promedio de respuesta ASGI</div>
        </div>

        <div className="p-4 rounded-xl bg-slate-900 border border-slate-800 shadow-lg">
          <div className="flex items-center justify-between text-xs text-slate-400 mb-1">
            <span>Disponibilidad & Errores 5xx</span>
            <ShieldCheck className="h-4 w-4 text-emerald-400" />
          </div>
          <div className="text-2xl font-bold font-mono text-emerald-400">
            {parsedMetrics.error5xxRequests === 0
              ? "100.0%"
              : `${Math.max(
                  0,
                  100 -
                    (parsedMetrics.error5xxRequests /
                      Math.max(1, parsedMetrics.totalHttpRequests)) *
                      100,
                ).toFixed(1)}%`}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            {parsedMetrics.error5xxRequests} errores internos registrados
          </div>
        </div>

        <div className="p-4 rounded-xl bg-slate-900 border border-slate-800 shadow-lg">
          <div className="flex items-center justify-between text-xs text-slate-400 mb-1">
            <span>Series & Solvers Activos</span>
            <Cpu className="h-4 w-4 text-indigo-400" />
          </div>
          <div className="text-2xl font-bold font-mono text-indigo-400">
            {parsedMetrics.samples.length}
          </div>
          <div className="text-[11px] text-slate-400 mt-1">Muestras OpenMetrics exportadas</div>
        </div>
      </div>

      {metricsQuery.isLoading && (
        <div className="p-8 rounded-xl bg-slate-900 border border-slate-800 text-center text-slate-400 text-sm flex items-center justify-center gap-2">
          <RefreshCw className="h-4 w-4 animate-spin text-sky-400" />
          Obteniendo telemetría Prometheus en vivo...
        </div>
      )}

      {metricsQuery.isError && (
        <div className="p-4 rounded-xl bg-rose-950/40 border border-rose-800 text-xs text-rose-300">
          No se pudo conectar con el colector /metrics: {String(metricsQuery.error)}
        </div>
      )}

      {metricsQuery.isSuccess && parsedMetrics.isHtmlFallback && (
        <div className="p-4 rounded-xl bg-amber-950/40 border border-amber-800 text-xs text-amber-200">
          Aviso defensivo: El proxy devolvió contenido HTML en lugar de texto OpenMetrics. Verifique
          que el servidor backend en el puerto 8000 esté activo.
        </div>
      )}

      {metricsQuery.isSuccess && !parsedMetrics.isHtmlFallback && (
        <div className="rounded-xl bg-slate-900 border border-slate-800 shadow-xl overflow-hidden">
          <div className="px-5 py-3.5 border-b border-slate-800 flex items-center justify-between">
            <h3 className="text-sm font-semibold text-slate-200 flex items-center gap-2">
              <Activity className="h-4 w-4 text-sky-400" />
              Catálogo de Series Temporales Prometheus ({filteredSamples.length})
            </h3>
            <button
              type="button"
              onClick={() => setShowRawMetrics((prev) => !prev)}
              className="text-xs text-sky-400 hover:text-sky-300 font-mono flex items-center gap-1.5"
            >
              <Terminal className="h-3.5 w-3.5" />
              {showRawMetrics ? "Ocultar Salida Raw OpenMetrics" : "Ver Salida Raw OpenMetrics"}
            </button>
          </div>

          <div className="max-h-[420px] overflow-y-auto">
            <table className="w-full text-left border-collapse">
              <thead className="bg-slate-950/80 sticky top-0 text-[11px] uppercase font-mono text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="py-2.5 px-4">Métrica</th>
                  <th className="py-2.5 px-4">Etiquetas (Labels)</th>
                  <th className="py-2.5 px-4">Tipo</th>
                  <th className="py-2.5 px-4 text-right">Valor Actual</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 text-xs font-mono">
                {filteredSamples.length > 0 ? (
                  filteredSamples.slice(0, 100).map((sample) => (
                    <tr
                      key={`${sample.name}-${sample.labels}`}
                      className="hover:bg-slate-800/40 transition"
                    >
                      <td className="py-2.5 px-4">
                        <div className="font-semibold text-sky-400">{sample.name}</div>
                        {sample.help && (
                          <div className="text-[11px] font-sans text-slate-400 truncate max-w-md">
                            {sample.help}
                          </div>
                        )}
                      </td>
                      <td className="py-2.5 px-4 text-slate-300">
                        {sample.labels ? (
                          <span className="px-2 py-0.5 rounded bg-slate-950 border border-slate-800 text-[11px] text-emerald-300">
                            {sample.labels}
                          </span>
                        ) : (
                          <span className="text-slate-600">—</span>
                        )}
                      </td>
                      <td className="py-2.5 px-4 text-slate-400">{sample.type}</td>
                      <td className="py-2.5 px-4 text-right font-bold text-white">
                        {Number.isInteger(sample.value) ? sample.value : sample.value.toFixed(4)}
                      </td>
                    </tr>
                  ))
                ) : (
                  <tr>
                    <td colSpan={4} className="py-8 text-center text-slate-500 font-sans">
                      No se encontraron series coincidentes con "{metricsFilter}".
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>

          {showRawMetrics && (
            <div className="p-4 bg-slate-950 border-t border-slate-800 max-h-[320px] overflow-y-auto font-mono text-xs space-y-1">
              {filteredRawLines.map(({ key, line }) => (
                <div
                  key={key}
                  className={
                    line.startsWith("# HELP")
                      ? "text-sky-400 font-semibold mt-2"
                      : line.startsWith("# TYPE")
                        ? "text-slate-500 italic"
                        : line.includes("http_")
                          ? "text-emerald-400"
                          : line.includes("quant") || line.includes("solver")
                            ? "text-indigo-400"
                            : "text-slate-300"
                  }
                >
                  {line}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
