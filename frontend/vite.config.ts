import path from "path";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Backend the dev server proxies to. Server-side only (no VITE_ prefix, never reaches the bundle);
// Docker Compose overrides it with the backend service name.
const backendProxy = {
  target: process.env.API_PROXY_TARGET || "http://127.0.0.1:8000",
  changeOrigin: true,
  secure: false,
};

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          const normalized = id.replace(/\\/g, "/");
          if (/\/node_modules\/(react|react-dom|scheduler)\//.test(normalized)) {
            return "vendor-react";
          }
          if (/\/node_modules\/@tanstack\//.test(normalized)) {
            return "vendor-query";
          }
          if (/\/node_modules\/axios\//.test(normalized)) {
            return "vendor-http";
          }
          return undefined;
        },
      },
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": backendProxy,
      "/ws": { ...backendProxy, ws: true },
      "/health": backendProxy,
      "/ready": backendProxy,
      "/metrics": backendProxy,
    },
  },
});
