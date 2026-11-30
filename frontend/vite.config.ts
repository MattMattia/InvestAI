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
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": backendProxy,
      "/health": backendProxy,
      "/ready": backendProxy,
      "/metrics": backendProxy,
    },
  },
});
