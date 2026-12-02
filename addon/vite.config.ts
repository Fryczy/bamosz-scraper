import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Provided by Wealthfolio at runtime; must not be bundled.
const hostProvided = ["@wealthfolio/addon-sdk", "react", "react-dom", "react-dom/client", "react/jsx-runtime", "react/jsx-dev-runtime"];

export default defineConfig({
  plugins: [react()],
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  build: {
    target: ["chrome107", "edge107", "firefox104", "safari16"],
    lib: { entry: "src/addon.tsx", fileName: () => "addon.js", formats: ["es"] },
    rollupOptions: { external: hostProvided },
    outDir: "dist",
    minify: true,
    sourcemap: false,
  },
});
