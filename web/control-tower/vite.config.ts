import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The API is served from a different origin in development; everything under /v1 is proxied so
// the browser never sees a cross-origin request and no CORS relaxation is needed in the API.
// In demo mode (DuckDB-WASM), no proxy is used: the data source is a local .duckdb file.
export default defineConfig({
  plugins: [react()],
  base: process.env.VITE_BASE_PATH ?? "/tideline/",
  server: {
    port: 5174,
    strictPort: true,
    proxy: {
      "/v1": { target: process.env.TIDELINE_API ?? "http://localhost:8000", changeOrigin: true },
    },
  },
  build: { outDir: "dist", sourcemap: true },
});
