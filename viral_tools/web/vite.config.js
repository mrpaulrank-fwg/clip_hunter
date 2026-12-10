import { defineConfig } from "vite";

const apiPort = process.env.CLIP_API_PORT || "8010";

export default defineConfig({
  esbuild: { jsx: "automatic" },
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    // Codespaces forwarded URLs end with .app.github.dev
    allowedHosts: [".app.github.dev"],
    hmr: process.env.CODESPACES ? { clientPort: 443 } : undefined,
    // The browser only talks to Vite; API keys stay on the server side.
    proxy: { "/api": { target: `http://127.0.0.1:${apiPort}` } },
  },
});
