import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the UI is served by Vite and the API by `brrr serve`.
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://127.0.0.1:8377" } },
  build: { outDir: "dist", emptyOutDir: true },
});
