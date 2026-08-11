import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 构建产物 = console/ui/dist（FastAPI 单端口 serve；base 相对路径保证
// 任意子路径挂载可用）
export default defineConfig({
  plugins: [react()],
  base: "/",
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8787",
    },
  },
});
