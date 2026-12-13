import { defineConfig } from "vite";
export default defineConfig(({ command }) => ({
  base: command === "build" ? "/static/ui/" : "/",
  build: { outDir: "../static/ui", emptyOutDir: true },
  server: {
    host: "127.0.0.1",
    proxy: Object.fromEntries(
      [
        "/api",
        "/customers",
        "/dashboard",
        "/profile",
        "/agent",
        "/deals",
        "/team",
        "/workflow",
        "/outbox",
        "/login",
        "/static",
        "/knowledge",
        "/billing",
        "/platform",
        "/logout",
      ].map((path) => [path, "http://127.0.0.1:5088"]),
    ),
  },
}));
