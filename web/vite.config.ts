import { defineConfig } from "vite";

const api = new URL(process.env.SECOND_BRAIN_WEB_API_ORIGIN || "http://127.0.0.1:8000");
if (api.protocol !== "http:" || api.hostname !== "127.0.0.1" || api.origin !== api.href.slice(0, -1)) {
  throw new Error("The Web API origin must be a loopback HTTP origin.");
}

const proxy = {
  "^/(session|owner|projects|inbox|ideas|decisions|evidence|testing|sources|captures|brief|rss)(/|\\?|$)": {
    target: api.origin,
    changeOrigin: true,
  },
};

export default defineConfig({
  server: { proxy },
  preview: { proxy },
});
