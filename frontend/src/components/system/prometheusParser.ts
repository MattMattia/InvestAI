export interface ParsedMetricSample {
  name: string;
  labels: string;
  value: number;
  rawValue: string;
  help?: string;
  type?: string;
}

export interface ParsedPrometheusPayload {
  isHtmlFallback: boolean;
  samples: ParsedMetricSample[];
  totalHttpRequests: number;
  error5xxRequests: number;
  avgLatencyMs: number;
  quantAndSchedulerOps: number;
  rawLines: string[];
}

export function parsePrometheusPayload(rawText: string): ParsedPrometheusPayload {
  if (!rawText || typeof rawText !== "string") {
    return {
      isHtmlFallback: false,
      samples: [],
      totalHttpRequests: 0,
      error5xxRequests: 0,
      avgLatencyMs: 0,
      quantAndSchedulerOps: 0,
      rawLines: [],
    };
  }

  const trimmed = rawText.trim().toLowerCase();
  if (trimmed.startsWith("<!doctype html") || trimmed.startsWith("<html")) {
    return {
      isHtmlFallback: true,
      samples: [],
      totalHttpRequests: 0,
      error5xxRequests: 0,
      avgLatencyMs: 0,
      quantAndSchedulerOps: 0,
      rawLines: [],
    };
  }

  const lines = rawText.split("\n");
  const helpMap: Record<string, string> = {};
  const typeMap: Record<string, string> = {};
  const samples: ParsedMetricSample[] = [];

  let totalHttpRequests = 0;
  let error5xxRequests = 0;
  let durationSum = 0;
  let durationCount = 0;
  let quantAndSchedulerOps = 0;

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) continue;

    if (line.startsWith("# HELP ")) {
      const rest = line.slice(7).trim();
      const firstSpace = rest.indexOf(" ");
      if (firstSpace > 0) {
        const mName = rest.slice(0, firstSpace).trim();
        helpMap[mName] = rest.slice(firstSpace + 1).trim();
      }
      continue;
    }

    if (line.startsWith("# TYPE ")) {
      const rest = line.slice(7).trim();
      const firstSpace = rest.indexOf(" ");
      if (firstSpace > 0) {
        const mName = rest.slice(0, firstSpace).trim();
        typeMap[mName] = rest.slice(firstSpace + 1).trim();
      }
      continue;
    }

    if (line.startsWith("#")) continue;

    const match = line.match(
      /^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{.*\})?\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|NaN|[+-]?Inf)$/,
    );
    if (match) {
      const name = match[1];
      const labels = match[2] ? match[2].slice(1, -1) : "";
      const rawValue = match[3];
      const value = Number(rawValue);
      const baseName = name.replace(/_(total|bucket|count|sum|created)$/, "");

      samples.push({
        name,
        labels,
        value: Number.isFinite(value) ? value : 0,
        rawValue,
        help: helpMap[name] || helpMap[baseName],
        type: typeMap[name] || typeMap[baseName] || "gauge/counter",
      });

      if (Number.isFinite(value)) {
        if (name.endsWith("http_requests_total")) {
          totalHttpRequests += value;
          if (labels.includes('status="5') || labels.includes('status_code="5')) {
            error5xxRequests += value;
          }
        } else if (name.endsWith("http_request_duration_seconds_sum")) {
          durationSum += value;
        } else if (name.endsWith("http_request_duration_seconds_count")) {
          durationCount += value;
        } else if (
          name.includes("quant") ||
          name.includes("solver") ||
          name.includes("scheduler") ||
          name.includes("cache")
        ) {
          if (!name.endsWith("_created") && !name.endsWith("_bucket")) {
            quantAndSchedulerOps += value;
          }
        }
      }
    }
  }

  const avgLatencyMs =
    durationCount > 0 ? Math.round((durationSum / durationCount) * 1000 * 100) / 100 : 0;

  return {
    isHtmlFallback: false,
    samples,
    totalHttpRequests,
    error5xxRequests,
    avgLatencyMs,
    quantAndSchedulerOps,
    rawLines: lines,
  };
}
