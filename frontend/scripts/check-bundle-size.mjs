import { readFileSync, statSync } from "node:fs";
import path from "node:path";

const BUDGET_BYTES = 500_000;
const distDir = path.resolve(process.cwd(), "dist");
const indexPath = path.join(distDir, "index.html");

const html = readFileSync(indexPath, "utf8");

const entryMatches = [...html.matchAll(/<script[^>]+type="module"[^>]+src="([^"]+)"/g)];
if (entryMatches.length === 0) {
  console.error("ERROR: No <script type=\"module\" src=\"...\"> found in dist/index.html");
  process.exit(1);
}

const preloadMatches = [...html.matchAll(/<link[^>]+rel="modulepreload"[^>]+href="([^"]+)"/g)];

const assets = [];
const seen = new Set();

for (const match of entryMatches) {
  const href = match[1];
  if (!seen.has(href)) {
    seen.add(href);
    assets.push({ kind: "entry", href });
  }
}

for (const match of preloadMatches) {
  const href = match[1];
  if (!seen.has(href)) {
    seen.add(href);
    assets.push({ kind: "modulepreload", href });
  }
}

let totalBytes = 0;
console.log("Initial JS bundle budget check:");
console.log("kind           size (kB)   bytes      asset");
console.log("-------------  ---------   ---------  -----");

for (const asset of assets) {
  const rel = asset.href.replace(/^\//, "");
  const fullPath = path.join(distDir, rel);
  const bytes = statSync(fullPath).size;
  totalBytes += bytes;
  const kb = (bytes / 1000).toFixed(2).padStart(9);
  const b = String(bytes).padStart(9);
  console.log(`${asset.kind.padEnd(13)}  ${kb}   ${b}  ${asset.href}`);
}

console.log("-------------  ---------   ---------  -----");
console.log(
  `TOTAL          ${(totalBytes / 1000).toFixed(2).padStart(9)}   ${String(totalBytes).padStart(9)}  (limit: ${BUDGET_BYTES} bytes / 500.00 kB)`,
);

if (totalBytes >= BUDGET_BYTES) {
  console.error(
    `FAIL: Initial JS bundle (${totalBytes} bytes) exceeds budget (${BUDGET_BYTES} bytes).`,
  );
  process.exit(1);
}

console.log("PASS: Initial JS bundle is within budget.");
