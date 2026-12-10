import { defineConfig } from "vite";

export default defineConfig({
  server: {
    proxy: {
      "/trips": process.env.TRIPLOGIC_BACKEND_URL ?? "http://127.0.0.1:8000",
    },
  },
});
