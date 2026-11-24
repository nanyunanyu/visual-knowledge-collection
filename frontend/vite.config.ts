import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";
export default defineConfig({
  plugins: [vue()],
  server: { proxy: { "/api": process.env.WORKBENCH_API_PROXY || "http://127.0.0.1:18080" } },
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (!id.includes("node_modules")) return;
          if (id.includes("element-plus") || id.includes("@element-plus")) return "element-plus";
          if (id.includes("vue") || id.includes("pinia")) return "vue-vendor";
        },
      },
    },
  },
});
