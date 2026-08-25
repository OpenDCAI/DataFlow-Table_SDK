import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server proxies /api to the FastAPI backend on :8001 so the SPA and API
// share an origin (avoids CORS in dev and keeps EventSource happy).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://localhost:8001",
        changeOrigin: true,
      },
    },
  },
  build: {
    rollupOptions: {
      output: {
        // Split the heavy vendors into their own chunks so the main bundle
        // stays small and each can be cached independently.
        manualChunks: {
          react: ["react", "react-dom"],
          echarts: ["echarts", "echarts-for-react"],
          markdown: ["react-markdown", "remark-gfm"],
        },
      },
    },
  },
});
